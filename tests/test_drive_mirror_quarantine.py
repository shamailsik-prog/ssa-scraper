"""Drive mirror: skip quarantined corpus, race-safe folders, dry-run dedupe plan.

No network. Google Drive is an in-memory stand-in for the v3 files() resource.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import re
import threading
import time
from datetime import datetime, timezone

import pytest

from scraper.config import settings
from scraper.models import (
    ArchiveObject,
    ArchiveTarget,
    DocumentQuarantine,
    Judgment,
    Statute,
    StatuteSection,
    StatuteSectionVersion,
)
from scraper.storage.adapters import GoogleDriveAdapter
from scraper.storage.archive import ArchiveMirror

FOLDER = "application/vnd.google-apps.folder"


class _Call:
    def __init__(self, fn):
        self._fn = fn

    def execute(self):
        return self._fn()


class FakeRedis:
    """SET NX lock stand-in. No sockets."""

    def __init__(self):
        self.store: dict[str, str] = {}
        self._lock = threading.Lock()
        self.sets = 0
        self.held_during_create = False

    def set(self, key, value, nx=False, ex=None):
        with self._lock:
            self.sets += 1
            if nx and key in self.store:
                return None
            self.store[key] = value
            return True

    def eval(self, script, numkeys, key, token):
        with self._lock:
            if self.store.get(key) == token:
                del self.store[key]
                return 1
        return 0


class _Files:
    def __init__(self, root: str, *, race: bool = False):
        self.items = {
            root: {
                "id": root,
                "name": "root",
                "mimeType": FOLDER,
                "parents": [],
                "createdTime": "2000-01-01T00:00:00.000Z",
            }
        }
        self.data: dict[str, bytes] = {}
        self.calls = []
        self._ids = (f"id{n}" for n in itertools.count())
        self._lock = threading.Lock()
        self.race = race
        self._year_arrivals: list[int] = []
        self.redis: FakeRedis | None = None
        self._clock = itertools.count(1)

    def _record(self, method, kwargs):
        self.calls.append((method, kwargs))

    def _stamp(self) -> str:
        n = next(self._clock)
        return f"2024-01-01T00:00:{n:02d}.000Z"

    def _match(self, q: str):
        parent_m = re.search(r"'([^']+)' in parents", q)
        parent = parent_m.group(1) if parent_m else None
        name_m = re.search(r"name = '((?:[^'\\]|\\.)*)'", q)
        name = name_m.group(1).replace("\\'", "'") if name_m else None
        want_folder = "mimeType = 'application/vnd.google-apps.folder'" in q
        not_folder = "mimeType != 'application/vnd.google-apps.folder'" in q
        out = []
        for f in self.items.values():
            if parent is not None and parent not in f["parents"]:
                continue
            if name is not None and f["name"] != name:
                continue
            if want_folder and f["mimeType"] != FOLDER:
                continue
            if not_folder and f["mimeType"] == FOLDER:
                continue
            out.append(f)
        return out

    def _row(self, f):
        return {
            "id": f["id"],
            "name": f["name"],
            "mimeType": f["mimeType"],
            "size": str(len(self.data.get(f["id"], b""))),
            "createdTime": f.get("createdTime"),
            "md5Checksum": f.get("md5Checksum"),
            "parents": list(f["parents"]),
        }

    def list(self, q, fields, pageSize, pageToken=None, **kwargs):
        self._record("list", kwargs)

        def run():
            with self._lock:
                matched = self._match(q)
                name_m = re.search(r"name = '((?:[^'\\]|\\.)*)'", q)
                name = name_m.group(1).replace("\\'", "'") if name_m else None
                empty_year = self.race and name == "1990" and not matched and "mimeType = 'application/vnd.google-apps.folder'" in q
                if empty_year:
                    self._year_arrivals.append(threading.get_ident())
                start = int(pageToken or 0)
                chunk = matched[start : start + pageSize]
                nxt = start + pageSize
                token = str(nxt) if nxt < len(matched) else None
                rows = [self._row(f) for f in chunk]
            if empty_year:
                deadline = time.monotonic() + 0.4
                while len(self._year_arrivals) < 2 and time.monotonic() < deadline:
                    time.sleep(0.01)
            return {"files": rows, "nextPageToken": token}

        return _Call(run)

    def create(self, body, fields, media_body=None, **kwargs):
        self._record("create", kwargs)

        def run():
            if body.get("name") == "1990" and body.get("mimeType") == FOLDER and self.redis is not None:
                self.redis.held_during_create = bool(self.redis.store)
            with self._lock:
                fid = next(self._ids)
                mime = body.get("mimeType", "application/octet-stream")
                item = {
                    "id": fid,
                    "name": body["name"],
                    "mimeType": mime,
                    "parents": list(body["parents"]),
                    "createdTime": body.get("createdTime") or self._stamp(),
                }
                if media_body is not None:
                    data = media_body.getbytes(0, media_body.size())
                    self.data[fid] = data
                    item["md5Checksum"] = hashlib.md5(data).hexdigest()
                self.items[fid] = item
                if body.get("name") == "1990" and mime == FOLDER and kwargs.get("inject_older_sibling"):
                    older = next(self._ids)
                    self.items[older] = {
                        "id": older,
                        "name": "1990",
                        "mimeType": FOLDER,
                        "parents": list(body["parents"]),
                        "createdTime": "2010-06-01T00:00:00.000Z",
                    }
                    self._injected_older = older
                return {"id": fid, "createdTime": item["createdTime"]}

        return _Call(run)

    def get(self, fileId, fields, **kwargs):
        self._record("get", kwargs)

        def run():
            with self._lock:
                item = self.items[fileId]
                return self._row(item) | {"size": str(len(self.data.get(fileId, b"")))}

        return _Call(run)

    def get_media(self, fileId, **kwargs):
        self._record("get_media", kwargs)
        return _Call(lambda: self.data[fileId])

    def update(self, fileId, addParents=None, removeParents=None, body=None, **kwargs):
        self._record("update", {"addParents": addParents, "removeParents": removeParents, **kwargs})

        def run():
            with self._lock:
                item = self.items[fileId]
                if removeParents:
                    for parent in str(removeParents).split(","):
                        if parent in item["parents"]:
                            item["parents"].remove(parent)
                if addParents:
                    for parent in str(addParents).split(","):
                        if parent not in item["parents"]:
                            item["parents"].append(parent)
                if body and body.get("name"):
                    item["name"] = body["name"]
                return {"id": fileId, "parents": list(item["parents"])}

        return _Call(run)

    def delete(self, **kwargs):
        raise AssertionError("drive mirror must not permanently delete")


class _Service:
    def __init__(self, root: str, *, race: bool = False):
        self._files = _Files(root, race=race)

    def files(self):
        return self._files


def _adapter(service: _Service, **config) -> GoogleDriveAdapter:
    return GoogleDriveAdapter({"folder_id": "ROOT", "root": "", **config}, service=service)


def _add_folder(files: _Files, parent: str, name: str, created: str, fid: str | None = None) -> str:
    fid = fid or next(files._ids)
    files.items[fid] = {
        "id": fid,
        "name": name,
        "mimeType": FOLDER,
        "parents": [parent],
        "createdTime": created,
    }
    return fid


def _add_file(files: _Files, parent: str, name: str, md5: str, fid: str, created: str = "2020-01-01T00:00:00.000Z") -> str:
    files.items[fid] = {
        "id": fid,
        "name": name,
        "mimeType": "text/plain",
        "parents": [parent],
        "createdTime": created,
        "md5Checksum": md5,
    }
    files.data[fid] = md5.encode()
    return fid


@pytest.mark.no_db
def test_concurrent_folder_create_uses_one_canonical_year_folder():
    """Two writers of SCMR/1990/<citation> must not each create a 1990 folder."""
    service = _Service("ROOT", race=True)
    redis = FakeRedis()
    service.files().redis = redis
    left = _adapter(service, folder_lock_redis=redis)
    right = _adapter(service, folder_lock_redis=redis)

    def write(adapter, leaf: str):
        adapter.put(f"Citations/SCMR/1990/{leaf}/judgment.txt", b"text-" + leaf.encode(), "text/plain")

    threads = [
        threading.Thread(target=write, args=(left, "CASE_A")),
        threading.Thread(target=write, args=(right, "CASE_B")),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
    assert all(not thread.is_alive() for thread in threads)
    years = [f for f in service.files().items.values() if f["name"] == "1990"]
    assert len(years) == 1
    year_id = years[0]["id"]
    cases = [f for f in service.files().items.values() if f["name"] in {"CASE_A", "CASE_B"}]
    assert len(cases) == 2
    assert all(year_id in f["parents"] for f in cases)
    assert redis.sets >= 1
    assert redis.held_during_create is True


@pytest.mark.no_db
def test_existing_duplicate_year_folders_oldest_receives_the_file():
    service = _Service("ROOT")
    files = service.files()
    citations = _add_folder(files, "ROOT", "Citations", "2000-06-01T00:00:00.000Z", "citations")
    scmr = _add_folder(files, citations, "SCMR", "2001-01-01T00:00:00.000Z", "scmr")
    newer = _add_folder(files, scmr, "1990", "2020-01-01T00:00:00.000Z", "year-new")
    older = _add_folder(files, scmr, "1990", "1991-01-01T00:00:00.000Z", "year-old")
    adapter = _adapter(service)
    adapter.put("Citations/SCMR/1990/CASE/judgment.txt", b"body", "text/plain")
    case_folders = [f for f in files.items.values() if f["name"] == "CASE"]
    assert len(case_folders) == 1
    assert case_folders[0]["parents"] == [older]
    assert newer not in case_folders[0]["parents"]


@pytest.mark.no_db
def test_create_requeries_and_keeps_the_older_sibling(monkeypatch):
    service = _Service("ROOT")
    files = service.files()
    real_create = files.create

    def create(body, fields, media_body=None, **kwargs):
        if body.get("name") == "1990" and body.get("mimeType") == FOLDER:
            kwargs = {**kwargs, "inject_older_sibling": True}
        return real_create(body, fields, media_body=media_body, **kwargs)

    monkeypatch.setattr(files, "create", create)
    adapter = _adapter(service)
    adapter.put("Citations/SCMR/1990/CASE/judgment.txt", b"body", "text/plain")
    years = [f for f in files.items.values() if f["name"] == "1990"]
    assert len(years) == 2
    older = next(f for f in years if f["createdTime"].startswith("2010"))
    case_folders = [f for f in files.items.values() if f["name"] == "CASE"]
    assert case_folders[0]["parents"] == [older["id"]]


@pytest.mark.no_db
def test_quarantine_reconcile_flag_defaults_to_dry_run():
    field = settings.model_fields["ARCHIVE_QUARANTINE_RECONCILE_APPLY"]
    assert field.default is False


@pytest.mark.no_db
def test_move_key_hides_a_file_that_lives_only_in_the_newer_duplicate():
    service = _Service("ROOT")
    files = service.files()
    citations = _add_folder(files, "ROOT", "Citations", "2000-06-01T00:00:00.000Z", "citations")
    scmr = _add_folder(files, citations, "SCMR", "2001-01-01T00:00:00.000Z", "scmr")
    _add_folder(files, scmr, "1990", "1991-01-01T00:00:00.000Z", "year-old")
    newer = _add_folder(files, scmr, "1990", "2020-01-01T00:00:00.000Z", "year-new")
    case = _add_folder(files, newer, "CASE", "2020-02-01T00:00:00.000Z", "case-new")
    _add_file(files, case, "judgment.txt", "abc", "file-1")
    adapter = _adapter(service)
    adapter.move_key("Citations/SCMR/1990/CASE/judgment.txt", "_hidden/Citations/SCMR/1990/CASE/judgment.txt")
    assert "year-new" not in files.items["file-1"]["parents"]
    dest_parent = files.items["file-1"]["parents"][0]
    assert files.items[dest_parent]["name"] == "CASE"
    seen = set()
    cursor = files.items[dest_parent]["parents"][0]
    names = []
    while cursor and cursor not in seen:
        seen.add(cursor)
        node = files.items[cursor]
        names.append(node["name"])
        cursor = node["parents"][0] if node["parents"] else None
    assert "_hidden" in names
    assert not any(method == "delete" for method, _ in files.calls)


@pytest.mark.no_db
def test_move_key_resumes_when_the_file_is_already_under_hidden():
    """A crashed run can move the Drive file before the ledger commit. The next attempt must succeed."""
    service = _Service("ROOT")
    files = service.files()
    hidden = _add_folder(files, "ROOT", "_hidden", "2024-01-01T00:00:00.000Z", "hidden")
    citations = _add_folder(files, hidden, "Citations", "2024-01-01T00:00:01.000Z", "citations")
    scmr = _add_folder(files, citations, "SCMR", "2024-01-01T00:00:02.000Z", "scmr")
    year = _add_folder(files, scmr, "1990", "2024-01-01T00:00:03.000Z", "year")
    case = _add_folder(files, year, "CASE", "2024-01-01T00:00:04.000Z", "case")
    _add_file(files, case, "judgment.txt", "abc", "file-1")
    adapter = _adapter(service)
    src = "Citations/SCMR/1990/CASE/judgment.txt"
    dest = "_hidden/Citations/SCMR/1990/CASE/judgment.txt"
    adapter.move_key(src, dest)
    assert files.items["file-1"]["parents"] == [case]
    assert not any(method == "update" for method, _ in files.calls)
    assert not any(method == "delete" for method, _ in files.calls)


@pytest.mark.no_db
def test_dedupe_plan_lists_groups_and_does_not_move_until_apply(capsys):
    from scraper.storage import adapters as adapter_mod
    from scraper.storage.drive_dedupe import main

    service = _Service("ROOT")
    files = service.files()
    scmr = _add_folder(files, "ROOT", "SCMR", "2001-01-01T00:00:00.000Z", "scmr")
    clc = _add_folder(files, "ROOT", "CLC", "2001-01-01T00:00:00.000Z", "clc")
    old = _add_folder(files, scmr, "1990", "1991-01-01T00:00:00.000Z", "year-old")
    new = _add_folder(files, scmr, "1990", "2020-01-01T00:00:00.000Z", "year-new")
    old_clc = _add_folder(files, clc, "1979", "1979-01-01T00:00:00.000Z", "clc-old")
    _add_folder(files, clc, "1979", "1980-01-01T00:00:00.000Z", "clc-new")
    case_old = _add_folder(files, old, "CASE", "1991-02-01T00:00:00.000Z", "case-old")
    case_new = _add_folder(files, new, "CASE", "2020-02-01T00:00:00.000Z", "case-new")
    only = _add_folder(files, new, "ONLY", "2020-03-01T00:00:00.000Z", "only-new")
    _add_file(files, case_old, "judgment.txt", "aaa", "f-keep", "1991-03-01T00:00:00.000Z")
    _add_file(files, case_new, "judgment.txt", "aaa", "f-same", "2020-03-01T00:00:00.000Z")
    _add_file(files, case_old, "other.txt", "bbb", "f-canon-other", "1991-04-01T00:00:00.000Z")
    _add_file(files, case_new, "other.txt", "ccc", "f-conflict", "2020-04-01T00:00:00.000Z")
    _add_file(files, only, "extra.txt", "ddd", "f-move", "2020-05-01T00:00:00.000Z")
    _add_file(files, old_clc, "note.txt", "eee", "clc-file")
    adapter = _adapter(service)

    # Page size of 2 forces the walker to follow nextPageToken (3 SCMR children would be Citations... here siblings under SCMR are 2).
    # A third 1990 is added so one parent has 3 duplicate folders.
    _add_folder(files, scmr, "1990", "2015-01-01T00:00:00.000Z", "year-mid")

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(adapter_mod, "DRIVE_LIST_PAGE_SIZE", 2)
    try:
        rc = main(["dedupe-plan"], adapter=adapter)
    finally:
        monkeypatch.undo()
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["apply"] is False
    by_parent = {(g["parent_id"], g["name"]): g for g in payload["groups"]}
    assert ("scmr", "1990") in by_parent
    assert ("clc", "1979") in by_parent
    group = by_parent[("scmr", "1990")]
    assert group["canonical_id"] == "year-old"
    assert set(group["duplicate_ids"]) == {"year-new", "year-mid"}
    actions = {(row["relative_path"], row["file_id"], row["action"], row["md5"]) for row in group["files"]}
    assert ("CASE/judgment.txt", "f-keep", "keep", "aaa") in actions
    assert ("CASE/judgment.txt", "f-same", "skip_same_md5", "aaa") in actions
    assert ("CASE/other.txt", "f-canon-other", "conflict", "bbb") in actions
    assert ("CASE/other.txt", "f-conflict", "conflict", "ccc") in actions
    assert ("ONLY/extra.txt", "f-move", "move", "ddd") in actions
    assert not any(method == "update" for method, _ in files.calls)
    assert not any(method == "delete" for method, _ in files.calls)
    for method, kwargs in files.calls:
        assert kwargs.get("supportsAllDrives") is True


@pytest.mark.no_db
def test_dedupe_plan_apply_moves_only_the_unique_file():
    from scraper.storage.drive_dedupe import main

    service = _Service("ROOT")
    files = service.files()
    scmr = _add_folder(files, "ROOT", "SCMR", "2001-01-01T00:00:00.000Z", "scmr")
    old = _add_folder(files, scmr, "1990", "1991-01-01T00:00:00.000Z", "year-old")
    new = _add_folder(files, scmr, "1990", "2020-01-01T00:00:00.000Z", "year-new")
    case_old = _add_folder(files, old, "CASE", "1991-02-01T00:00:00.000Z", "case-old")
    case_new = _add_folder(files, new, "CASE", "2020-02-01T00:00:00.000Z", "case-new")
    only = _add_folder(files, new, "ONLY", "2020-03-01T00:00:00.000Z", "only-new")
    _add_file(files, case_old, "judgment.txt", "aaa", "f-keep")
    _add_file(files, case_new, "judgment.txt", "aaa", "f-same")
    _add_file(files, case_old, "other.txt", "bbb", "f-canon-other")
    _add_file(files, case_new, "other.txt", "ccc", "f-conflict")
    _add_file(files, only, "extra.txt", "ddd", "f-move")
    adapter = _adapter(service)
    rc = main(["dedupe-plan", "--apply"], adapter=adapter)
    assert rc == 0
    assert files.items["f-same"]["parents"] == ["case-new"]
    assert files.items["f-conflict"]["parents"] == ["case-new"]
    assert files.items["f-keep"]["parents"] == ["case-old"]
    moved_parent = files.items["f-move"]["parents"][0]
    assert moved_parent != "only-new"
    assert files.items[moved_parent]["name"] == "ONLY"
    assert old in files.items[moved_parent]["parents"]
    assert not any(method == "delete" for method, _ in files.calls)


class _Recording:
    def __init__(self, puts: list[str], moves: list[tuple[str, str]]):
        self.puts = puts
        self.moves = moves

    def put(self, key, data, content_type="application/octet-stream"):
        self.puts.append(key)

    def exists(self, key):
        return False

    def size(self, key):
        return None

    def ensure_tree(self, key):
        return None

    def list(self, prefix):
        return []

    def get(self, key):
        raise FileNotFoundError(key)

    def check(self):
        return {"ok": True}

    def move_key(self, src, dest):
        self.moves.append((src, dest))


def _factory(box: dict):
    box.setdefault("puts", [])
    box.setdefault("moves", [])

    def factory(target_type, config):
        box["config"] = config
        box["opened"] = box.get("opened", 0) + 1
        return _Recording(box["puts"], box["moves"])

    return factory


async def _judgment(db, citation: str, reporter: str, year: int) -> Judgment:
    row = Judgment(
        canonical_citation=citation,
        reporter=reporter,
        year=year,
        court_name="Supreme Court",
        case_title="A versus B",
        full_text="The appeal is dismissed.",
        full_text_hash=hashlib.sha256(citation.encode()).hexdigest(),
        access_method="public",
        promoted_at=datetime(2099, 6, 1, tzinfo=timezone.utc),
    )
    db.add(row)
    await db.flush()
    return row


async def test_mirror_does_not_upload_quarantined_judgment_or_statute(db, monkeypatch):
    monkeypatch.setattr(settings, "ARCHIVE_BATCH_BYTES", 0)
    visible = await _judgment(db, "PLD 2024 SC 2", "PLD", 2024)
    hidden = await _judgment(db, "SCMR 1990 SC 1", "SCMR", 1990)
    db.add(DocumentQuarantine(doc_type="judgment", doc_id=hidden.id, reason="bad document", run_id="audit"))
    keep = Statute(name="Visible Act", jurisdiction="Federal", year_enacted=2020)
    dropped = Statute(name="Hidden Act", jurisdiction="Federal", year_enacted=1990)
    db.add_all([keep, dropped])
    await db.flush()
    for statute, number, body in ((keep, "1", "visible body"), (dropped, "1", "hidden body")):
        section = StatuteSection(statute_id=statute.id, section_number=number)
        db.add(section)
        await db.flush()
        db.add(
            StatuteSectionVersion(
                section_id=section.id,
                version_no=1,
                section_text=body,
                text_hash=hashlib.sha256(body.encode()).hexdigest(),
            )
        )
    db.add(DocumentQuarantine(doc_type="statute", doc_id=dropped.id, reason="quarantined", run_id="e0db6058"))
    db.add(ArchiveTarget(name="local", target_type="local_path", root_path="/tmp/archive-test"))
    await db.flush()
    box: dict = {}
    mirror = ArchiveMirror(db, adapter_factory=_factory(box))
    await mirror.mirror_pending(limit=20)
    await mirror.mirror_statutes()
    puts = box["puts"]
    assert any("PLD_2024_SC_2" in key for key in puts)
    assert not any("SCMR_1990" in key for key in puts)
    assert any(key.startswith("Statutes/Federal/Visible_Act/") for key in puts)
    assert not any("Hidden_Act" in key for key in puts)
    assert visible.id != hidden.id


async def test_reconcile_quarantine_dry_run_logs_and_apply_moves(db, monkeypatch, caplog):
    hidden = await _judgment(db, "SCMR 1990 SC 1", "SCMR", 1990)
    db.add(DocumentQuarantine(doc_type="judgment", doc_id=hidden.id, reason="bad document", run_id="audit"))
    target = ArchiveTarget(name="drive", target_type="google_drive", root_path="")
    db.add(target)
    await db.flush()
    key = "Citations/SCMR/1990/SCMR_1990_SC_1/judgment.txt"
    statute = Statute(name="Hidden Act", jurisdiction="Federal", year_enacted=1990)
    visible_statute = Statute(name="Visible Act", jurisdiction="Federal", year_enacted=2020)
    db.add_all([statute, visible_statute])
    await db.flush()
    db.add(DocumentQuarantine(doc_type="statute", doc_id=statute.id, reason="quarantined", run_id="e0db6058"))
    for row, number, body in ((statute, "1", "hidden body"), (visible_statute, "1", "visible body")):
        section = StatuteSection(statute_id=row.id, section_number=number)
        db.add(section)
        await db.flush()
        db.add(
            StatuteSectionVersion(
                section_id=section.id,
                version_no=1,
                section_text=body,
                text_hash=hashlib.sha256((row.name + body).encode()).hexdigest(),
            )
        )
    statute_key = "Statutes/Federal/Hidden_Act/1/v1.txt"
    visible_key = "Statutes/Federal/Visible_Act/1/v1.txt"
    obj = ArchiveObject(
        target_id=target.id,
        object_key=key,
        content_hash="ab" * 32,
        byte_size=4,
        document_kind="text",
        judgment_id=hidden.id,
        access_method="public",
        status="written",
    )
    statute_obj = ArchiveObject(
        target_id=target.id,
        object_key=statute_key,
        content_hash="cd" * 32,
        byte_size=11,
        document_kind="text",
        access_method="public",
        status="written",
    )
    visible_obj = ArchiveObject(
        target_id=target.id,
        object_key=visible_key,
        content_hash="ef" * 32,
        byte_size=12,
        document_kind="text",
        access_method="public",
        status="written",
    )
    db.add_all([obj, statute_obj, visible_obj])
    await db.flush()
    box: dict = {}

    def factory(target_type, config):
        box["opened"] = box.get("opened", 0) + 1
        raise AssertionError("dry-run must not open the Drive adapter")

    mirror = ArchiveMirror(db, adapter_factory=factory)
    caplog.set_level("INFO")
    report = await mirror.reconcile_quarantine()
    assert report["apply"] is False
    assert report["would_move"] == [
        {"target": "drive", "from": key, "to": f"_hidden/{key}"},
        {"target": "drive", "from": statute_key, "to": f"_hidden/{statute_key}"},
    ]
    assert report["moved"] == []
    assert obj.object_key == key
    assert visible_obj.object_key == visible_key
    assert f"would move {key} -> _hidden/{key}" in caplog.text
    assert f"would move {statute_key} -> _hidden/{statute_key}" in caplog.text

    monkeypatch.setattr(settings, "ARCHIVE_QUARANTINE_RECONCILE_APPLY", True)
    mirror.adapter_factory = _factory(box)
    applied = await mirror.reconcile_quarantine()
    assert applied["apply"] is True
    assert box["moves"] == [(key, f"_hidden/{key}"), (statute_key, f"_hidden/{statute_key}")]
    assert obj.object_key == f"_hidden/{key}"
    assert statute_obj.object_key == f"_hidden/{statute_key}"
    assert visible_obj.object_key == visible_key
    assert box["config"].get("redis_folder_lock") is True

    again = await mirror.reconcile_quarantine()
    assert again["would_move"] == []
    assert again["moved"] == []
    assert box["moves"] == [(key, f"_hidden/{key}"), (statute_key, f"_hidden/{statute_key}")]


async def _quarantined_object(db, target: ArchiveTarget, citation: str, year: int) -> ArchiveObject:
    judgment = await _judgment(db, citation, "SCMR", year)
    db.add(DocumentQuarantine(doc_type="judgment", doc_id=judgment.id, reason="bad document", run_id="audit"))
    slug = citation.replace(" ", "_")
    obj = ArchiveObject(
        target_id=target.id,
        object_key=f"Citations/SCMR/{year}/{slug}/judgment.txt",
        content_hash=hashlib.sha256(citation.encode()).hexdigest(),
        byte_size=4,
        document_kind="text",
        judgment_id=judgment.id,
        access_method="public",
        status="written",
    )
    db.add(obj)
    await db.flush()
    return obj


async def test_quarantine_apply_commits_each_move_and_honors_the_batch(db, monkeypatch):
    monkeypatch.setattr(settings, "ARCHIVE_QUARANTINE_RECONCILE_APPLY", True)
    target = ArchiveTarget(name="drive", target_type="google_drive", root_path="")
    db.add(target)
    await db.flush()
    rows = [
        await _quarantined_object(db, target, f"SCMR {1990 + n} SC 1", 1990 + n)
        for n in range(3)
    ]
    box: dict = {}
    commits: list[list[str]] = []
    moves_seen_commits: list[int] = []
    real_commit = db.commit

    async def spy_commit():
        commits.append(sorted(row.object_key for row in rows))
        await real_commit()

    monkeypatch.setattr(db, "commit", spy_commit)

    class _Aware(_Recording):
        def move_key(self, src, dest):
            moves_seen_commits.append(len(commits))
            super().move_key(src, dest)

    def factory(target_type, config):
        box["opened"] = box.get("opened", 0) + 1
        return _Aware(box.setdefault("puts", []), box.setdefault("moves", []))

    mirror = ArchiveMirror(db, adapter_factory=factory, commit_progress=True)
    report = await mirror.reconcile_quarantine(limit=2)
    assert len(report["moved"]) == 2
    assert report["deferred"] == 1
    assert len(box["moves"]) == 2
    assert moves_seen_commits == [0, 1]
    assert len(commits) >= 2
    assert sum(key.startswith("_hidden/") for key in commits[0]) == 1
    assert sum(key.startswith("_hidden/") for key in commits[1]) == 2
    remaining = next(row.object_key for row in rows if not row.object_key.startswith("_hidden/"))
    rest = await mirror.reconcile_quarantine(limit=2)
    assert [entry["from"] for entry in rest["moved"]] == [remaining]
    assert rest["deferred"] == 0
    assert all(row.object_key.startswith("_hidden/") for row in rows)


async def test_quarantine_apply_stops_when_the_reconcile_budget_is_spent(db, monkeypatch):
    monkeypatch.setattr(settings, "ARCHIVE_QUARANTINE_RECONCILE_APPLY", True)
    target = ArchiveTarget(name="drive", target_type="google_drive", root_path="")
    db.add(target)
    await db.flush()
    row = await _quarantined_object(db, target, "SCMR 1990 SC 9", 1990)
    box: dict = {}
    mirror = ArchiveMirror(
        db,
        adapter_factory=_factory(box),
        deadline=time.monotonic() - 1,
        commit_progress=True,
    )
    report = await mirror.reconcile_quarantine()
    assert report["moved"] == []
    assert report["deferred"] == 1
    assert box.get("opened", 0) == 0
    assert row.object_key == "Citations/SCMR/1990/SCMR_1990_SC_9/judgment.txt"
