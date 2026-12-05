"""Connect with Google uses the OAuth device flow and the server's client, never pasted keys.

Google's endpoints are replaced with an in-process httpx transport. No test dials the network.
"""

from __future__ import annotations

import json
from urllib.parse import parse_qs

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select

from scraper.config import settings
from scraper.database import SessionLocal, run_async
from scraper.models import ArchiveTarget
from scraper.storage.archive import target_config
from scraper.storage.adapters import google_drive_credentials

DEVICE_CLIENT_ID = "1234567890-device.apps.googleusercontent.com"
DEVICE_SECRET = "device-secret-value"
DRIVE_FILE = "https://www.googleapis.com/auth/drive.file"
EMAIL = "owner.drive.check@example.com"


class FakeGoogle:
    """Scripted answers for the device-code, token, and Drive calls the connect flow makes."""

    def __init__(self):
        self.calls: list[httpx.Request] = []
        self.device_token = "pending"  # pending | slow | allow | deny | expired
        self.refresh = "ok"  # ok | revoked | down
        self.folder_id: str | None = None
        self.verification_url = "https://www.google.com/device"
        self.email = EMAIL

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        host, path = request.url.host, request.url.path
        if host == "oauth2.googleapis.com" and path == "/device/code":
            return httpx.Response(
                200,
                json={
                    "device_code": "device-code-secret",
                    "user_code": "WSD-SMQ",
                    "verification_url": self.verification_url,
                    "expires_in": 1800,
                    "interval": 5,
                },
            )
        if host == "oauth2.googleapis.com" and path == "/token":
            grant = parse_qs(request.content.decode()).get("grant_type", [""])[0]
            if grant == "urn:ietf:params:oauth:grant-type:device_code":
                return self._device_token_response()
            if grant == "refresh_token":
                return self._refresh_response()
            return httpx.Response(400, json={"error": "unsupported_grant_type"})
        if host == "www.googleapis.com" and path == "/drive/v3/about":
            token = request.headers.get("authorization", "")
            if not token.startswith("Bearer ya29."):
                return httpx.Response(401, json={"error": "unauthorized"})
            return httpx.Response(200, json={"user": {"emailAddress": self.email, "displayName": "Owner"}})
        if host == "www.googleapis.com" and path == "/drive/v3/files":
            if request.method == "GET":
                files = [{"id": self.folder_id, "name": "SIKANDER AI Corpus"}] if self.folder_id else []
                return httpx.Response(200, json={"files": files})
            body = json.loads(request.content.decode() or "{}")
            if body.get("name") != "SIKANDER AI Corpus" or body.get("mimeType") != "application/vnd.google-apps.folder":
                return httpx.Response(400, json={"error": "bad_folder_body"})
            if "parents" in body:
                return httpx.Response(400, json={"error": "folder_must_be_created_at_root"})
            return httpx.Response(200, json={"id": "created-folder-id", "name": "SIKANDER AI Corpus"})
        return httpx.Response(599, json={"error": "unexpected", "url": str(request.url)})

    def _device_token_response(self) -> httpx.Response:
        if self.device_token == "pending":
            return httpx.Response(428, json={"error": "authorization_pending"})
        if self.device_token == "slow":
            return httpx.Response(400, json={"error": "slow_down"})
        if self.device_token == "deny":
            return httpx.Response(400, json={"error": "access_denied"})
        if self.device_token == "expired":
            return httpx.Response(400, json={"error": "expired_token"})
        return httpx.Response(
            200,
            json={
                "access_token": "ya29.device-access",
                "refresh_token": "1//device-refresh",
                "expires_in": 3599,
                "scope": DRIVE_FILE,
                "token_type": "Bearer",
            },
        )

    def _refresh_response(self) -> httpx.Response:
        if self.refresh == "revoked":
            return httpx.Response(400, json={"error": "invalid_grant", "error_description": "Token has been expired or revoked."})
        if self.refresh == "down":
            return httpx.Response(503, json={"error": "backendError"})
        return httpx.Response(200, json={"access_token": "ya29.refreshed", "expires_in": 3599, "token_type": "Bearer"})

    def posted(self, host: str, path: str) -> list[httpx.Request]:
        return [c for c in self.calls if c.method == "POST" and c.url.host == host and c.url.path == path]


def _configure(monkeypatch, *, client_id: str = DEVICE_CLIENT_ID, secret: str = DEVICE_SECRET) -> None:
    monkeypatch.setattr(settings, "GOOGLE_OAUTH_CLIENT_ID", client_id, raising=False)
    monkeypatch.setattr(settings, "GOOGLE_OAUTH_CLIENT_SECRET", SecretStr(secret), raising=False)


def _install(monkeypatch, fake: FakeGoogle) -> None:
    import scraper.storage.google_oauth_device as device

    transport = httpx.MockTransport(fake)

    def _client():
        client = httpx.AsyncClient(transport=transport)

        async def _leave_open():
            return None

        # Each call opens a client. Closing it would close the shared mock transport.
        client.aclose = _leave_open
        return client

    monkeypatch.setattr(device, "_client", _client)


def _start(client, headers):
    return client.post("/admin/archive/google-drive/device/start", json={"mirror_login_session_rows": True}, headers=headers)


def _cfg(name: str = "google_drive") -> dict:
    async def _load():
        async with SessionLocal() as db:
            t = (await db.execute(select(ArchiveTarget).where(ArchiveTarget.name == name))).scalars().first()
            return None if t is None else target_config(t)

    return run_async(_load())


def test_drive_adapter_only_creates_files_and_folders():
    """drive.file can see only files this app creates. Creates, and parent moves, stay on that surface."""
    import inspect

    from scraper.storage.adapters import GoogleDriveAdapter

    src = inspect.getsource(GoogleDriveAdapter)
    assert "files().create" in src
    assert "files().update" in src and "addParents" in src and "removeParents" in src
    assert "files().delete" not in src
    assert "permissions(" not in src
    assert "trashed" not in src.replace("trashed = false", "")


def test_device_start_returns_a_code_and_uses_the_server_client(client, admin_headers, monkeypatch):
    fake = FakeGoogle()
    _configure(monkeypatch)
    _install(monkeypatch, fake)
    denied = client.post("/admin/archive/google-drive/device/start", json={})
    assert denied.status_code == 401
    r = client.post(
        "/admin/archive/google-drive/device/start",
        json={"client_id": "attacker-client", "client_secret": "attacker-secret-value", "mirror_login_session_rows": True},
        headers=admin_headers,
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == {"poll_id", "user_code", "verification_url", "expires_in_seconds", "interval"}
    assert body["user_code"] == "WSD-SMQ"
    assert body["verification_url"] == "https://www.google.com/device"
    assert body["interval"] == 5 and body["expires_in_seconds"] == 1800
    assert "device-code-secret" not in r.text and DEVICE_SECRET not in r.text and "attacker-secret-value" not in r.text
    form = parse_qs(fake.posted("oauth2.googleapis.com", "/device/code")[0].content.decode())
    assert form["client_id"] == [DEVICE_CLIENT_ID]
    assert form["scope"] == [DRIVE_FILE]
    assert "client_secret" not in form and "attacker-client" not in r.text


def test_device_start_replaces_a_verification_url_that_is_not_google(client, admin_headers, monkeypatch):
    fake = FakeGoogle()
    fake.verification_url = "https://evil.example/device"
    _configure(monkeypatch)
    _install(monkeypatch, fake)
    body = _start(client, admin_headers).json()
    assert body["verification_url"] == "https://www.google.com/device"


def test_device_start_needs_the_server_client_and_an_encryption_key(client, admin_headers, monkeypatch):
    fake = FakeGoogle()
    _install(monkeypatch, fake)
    _configure(monkeypatch, client_id="", secret="")
    missing = _start(client, admin_headers)
    assert missing.status_code == 409
    assert "GOOGLE_OAUTH_CLIENT_ID" in missing.text and "GOOGLE_OAUTH_CLIENT_SECRET" in missing.text
    assert fake.calls == []
    _configure(monkeypatch)
    monkeypatch.setattr(settings, "ENCRYPTION_KEY", "")
    locked = _start(client, admin_headers)
    assert locked.status_code == 409 and "ENCRYPTION_KEY" in locked.text


def test_device_poll_waits_then_stores_the_refresh_token_where_the_redirect_flow_does(client, admin_headers, monkeypatch):
    fake = FakeGoogle()
    _configure(monkeypatch)
    _install(monkeypatch, fake)
    started = _start(client, admin_headers).json()
    waiting = client.post("/admin/archive/google-drive/device/poll", json={"poll_id": started["poll_id"]}, headers=admin_headers)
    assert waiting.status_code == 200, waiting.text
    assert waiting.json() == {"status": "pending", "interval": 5}
    assert _cfg() is None
    fake.device_token = "allow"
    done = client.post("/admin/archive/google-drive/device/poll", json={"poll_id": started["poll_id"]}, headers=admin_headers)
    assert done.status_code == 200, done.text
    assert done.json() == {"status": "connected", "account_email": EMAIL, "folder_name": "SIKANDER AI Corpus"}
    assert "1//device-refresh" not in done.text and DEVICE_SECRET not in done.text and "device-code-secret" not in done.text
    again = client.post("/admin/archive/google-drive/device/poll", json={"poll_id": started["poll_id"]}, headers=admin_headers)
    assert again.status_code == 400
    assert len(fake.posted("www.googleapis.com", "/drive/v3/files")) == 1
    cfg = _cfg()
    assert cfg["refresh_token"] == "1//device-refresh"
    assert cfg["client_id"] == DEVICE_CLIENT_ID and cfg["client_secret"] == DEVICE_SECRET
    assert cfg["folder_id"] == "created-folder-id" and cfg["scope"] == DRIVE_FILE
    assert cfg["account_email"] == EMAIL and cfg["folder_name"] == "SIKANDER AI Corpus"
    creds = google_drive_credentials(cfg)
    assert creds.refresh_token == "1//device-refresh" and creds.client_id == DEVICE_CLIENT_ID
    assert list(creds.scopes) == [DRIVE_FILE]
    listing = client.get("/admin/archive", headers=admin_headers)
    assert "1//device-refresh" not in listing.text and DEVICE_SECRET not in listing.text
    public = client.get("/status.json").json()
    assert public["archive"]["google_drive"]["configured"] is True
    assert EMAIL not in json.dumps(public) and "1//device-refresh" not in json.dumps(public)
    token_form = parse_qs(fake.posted("oauth2.googleapis.com", "/token")[-1].content.decode())
    assert token_form["grant_type"] == ["urn:ietf:params:oauth:grant-type:device_code"]
    assert token_form["client_secret"] == [DEVICE_SECRET]


def test_device_poll_reuses_the_corpus_folder_this_app_already_created(client, admin_headers, monkeypatch):
    fake = FakeGoogle()
    fake.folder_id = "existing-folder"
    fake.device_token = "allow"
    _configure(monkeypatch)
    _install(monkeypatch, fake)
    started = _start(client, admin_headers).json()
    done = client.post("/admin/archive/google-drive/device/poll", json={"poll_id": started["poll_id"]}, headers=admin_headers)
    assert done.status_code == 200, done.text
    assert _cfg()["folder_id"] == "existing-folder"
    assert fake.posted("www.googleapis.com", "/drive/v3/files") == []


def test_device_poll_slow_down_asks_the_page_to_wait_longer(client, admin_headers, monkeypatch):
    fake = FakeGoogle()
    fake.device_token = "slow"
    _configure(monkeypatch)
    _install(monkeypatch, fake)
    started = _start(client, admin_headers).json()
    slowed = client.post("/admin/archive/google-drive/device/poll", json={"poll_id": started["poll_id"]}, headers=admin_headers)
    assert slowed.status_code == 200, slowed.text
    assert slowed.json() == {"status": "pending", "interval": 10}
    assert _cfg() is None


@pytest.mark.parametrize("mode,needle", [("deny", "did not grant"), ("expired", "expired")])
def test_device_poll_refusal_stores_nothing(client, admin_headers, monkeypatch, mode, needle):
    fake = FakeGoogle()
    fake.device_token = mode
    _configure(monkeypatch)
    _install(monkeypatch, fake)
    started = _start(client, admin_headers).json()
    refused = client.post("/admin/archive/google-drive/device/poll", json={"poll_id": started["poll_id"]}, headers=admin_headers)
    assert refused.status_code == 400 and needle in refused.text
    assert DEVICE_SECRET not in refused.text
    assert _cfg() is None
    unknown = client.post("/admin/archive/google-drive/device/poll", json={"poll_id": "not-a-real-poll-id"}, headers=admin_headers)
    assert unknown.status_code == 400


def test_status_shows_the_account_and_reconnect_when_the_grant_is_revoked(client, admin_headers, monkeypatch):
    fake = FakeGoogle()
    _configure(monkeypatch)
    _install(monkeypatch, fake)
    absent = client.get("/admin/archive/google-drive/status", headers=admin_headers)
    assert absent.status_code == 200, absent.text
    assert absent.json()["connection"] == "not_connected"
    assert absent.json()["server_oauth_configured"] is True
    assert absent.json()["account_email"] is None
    assert fake.calls == []

    seeded = client.post(
        "/admin/archive/targets",
        json={
            "name": "google_drive",
            "target_type": "google_drive",
            "config": {"client_id": "stored-client", "client_secret": "stored-secret-value", "refresh_token": "1//stored-refresh", "folder_id": "folder-1", "scope": DRIVE_FILE},
            "enabled": True,
            "mirror_login_session_rows": True,
        },
        headers=admin_headers,
    )
    assert seeded.status_code == 200, seeded.text
    ok = client.get("/admin/archive/google-drive/status", headers=admin_headers)
    assert ok.status_code == 200, ok.text
    body = ok.json()
    assert body["connection"] == "connected" and body["verified"] is True
    assert body["account_email"] == EMAIL and body["scope"] == DRIVE_FILE and body["scope_warning"] is None
    assert "1//stored-refresh" not in ok.text and "stored-secret-value" not in ok.text
    assert _cfg()["account_email"] == EMAIL
    refresh_form = parse_qs(fake.posted("oauth2.googleapis.com", "/token")[-1].content.decode())
    assert refresh_form["grant_type"] == ["refresh_token"]
    assert refresh_form["client_id"] == ["stored-client"] and refresh_form["refresh_token"] == ["1//stored-refresh"]

    fake.refresh = "revoked"
    revoked = client.get("/admin/archive/google-drive/status", headers=admin_headers)
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["connection"] == "reconnect_required"
    assert revoked.json()["verified"] is False
    assert "Reconnect" in revoked.json()["reason"] or "revoked" in revoked.json()["reason"].lower()

    _configure(monkeypatch, client_id="", secret="")
    still = client.get("/admin/archive/google-drive/status", headers=admin_headers)
    assert still.json()["server_oauth_configured"] is False
    assert still.json()["connection"] == "reconnect_required"
    public = json.dumps(client.get("/status.json").json())
    assert EMAIL not in public and "stored-secret-value" not in public


def test_status_keeps_a_working_connection_when_google_is_down_unless_the_error_is_revocation(client, admin_headers, monkeypatch):
    fake = FakeGoogle()
    fake.refresh = "down"
    _configure(monkeypatch)
    _install(monkeypatch, fake)
    client.post(
        "/admin/archive/targets",
        json={
            "name": "google_drive",
            "target_type": "google_drive",
            "config": {
                "client_id": "stored-client",
                "client_secret": "stored-secret-value",
                "refresh_token": "1//stored-refresh",
                "folder_id": "folder-1",
                "scope": "https://www.googleapis.com/auth/drive",
                "account_email": EMAIL,
            },
            "enabled": True,
        },
        headers=admin_headers,
    )
    down = client.get("/admin/archive/google-drive/status", headers=admin_headers).json()
    assert down["connection"] == "connected" and down["verified"] is False and down["account_email"] == EMAIL
    assert down["scope_warning"]

    async def _mark_revoked():
        async with SessionLocal() as db:
            t = (await db.execute(select(ArchiveTarget).where(ArchiveTarget.name == "google_drive"))).scalars().first()
            t.last_error = "invalid_grant: Token has been expired or revoked."
            await db.commit()

    run_async(_mark_revoked())
    marked = client.get("/admin/archive/google-drive/status", headers=admin_headers).json()
    assert marked["connection"] == "reconnect_required"

    async def _drop_token():
        async with SessionLocal() as db:
            t = (await db.execute(select(ArchiveTarget).where(ArchiveTarget.name == "google_drive"))).scalars().first()
            cfg = json.loads(settings.decrypt_value(t.config_encrypted))
            cfg.pop("refresh_token", None)
            t.config_encrypted = settings.encrypt_value(json.dumps(cfg))
            t.last_error = None
            await db.commit()

    run_async(_drop_token())
    missing = client.get("/admin/archive/google-drive/status", headers=admin_headers)
    assert missing.json()["connection"] == "reconnect_required"
    assert "1//stored-refresh" not in missing.text


def test_oauth_client_secret_is_masked_in_the_safe_settings_dump():
    from scraper.config import Settings

    s = Settings(DATABASE_URL="postgresql+asyncpg://x:y@localhost/db", REDIS_URL="redis://localhost/0", GOOGLE_OAUTH_CLIENT_SECRET="device-secret-value")
    dumped = json.dumps(s.model_dump_safe())
    assert "device-secret-value" not in dumped
    assert s.model_dump_safe()["GOOGLE_OAUTH_CLIENT_SECRET"] == "CONFIGURED"


def test_dashboard_connect_with_google_does_not_ask_for_keys(client):
    page = client.get("/dashboard").text
    head, details, rest = page.partition("<details")
    assert "Connect with Google" in head
    assert "https://www.google.com/device" in head
    assert "gdClientId" not in head and "gdClientSecret" not in head
    assert "Paste the OAuth client id" not in head
    assert 'id="gdClientId"' in details + rest
    assert 'id="gdClientSecret"' in details + rest
    assert "/admin/archive/google-drive/connect" in rest
    assert "connectWithGoogle" in head
    assert "Reconnect with Google" in rest
    assert "/admin/archive/google-drive/device/start" in rest
    assert "/admin/archive/google-drive/device/poll" in rest
    assert "/admin/archive/google-drive/status" in rest
