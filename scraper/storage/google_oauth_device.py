"""Google OAuth 2.0 device-code sign-in for the Archive tab's Connect with Google button.

A "TVs and Limited Input devices" client has no redirect URI, so the same flow works on a raw
IP and on an sslip.io host. Google only allows drive.file and drive.appdata on that client.
drive.file can see files and folders this app creates. It cannot open a folder made by another
app, which is why an existing-folder link stays on the advanced web-client path.

The mirror (GoogleDriveAdapter) creates files with files().create under the folder this flow
creates or reuses, and moves those app-created files with files().update (parents only).
It does not delete. Both stay inside drive.file.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Optional

import httpx

DEVICE_CODE_URL = "https://oauth2.googleapis.com/device/code"
OAUTH_EXCHANGE_URL = "https://oauth2.googleapis.com/token"
DRIVE_ABOUT_URL = "https://www.googleapis.com/drive/v3/about"
DRIVE_FILES_URL = "https://www.googleapis.com/drive/v3/files"
DRIVE_FILE_SCOPE = "https://www.googleapis.com/auth/drive.file"
DEVICE_VERIFICATION_URL = "https://www.google.com/device"
CORPUS_FOLDER_NAME = "SIKANDER AI Corpus"
_USER_CODE = re.compile(r"[A-Za-z0-9-]{4,32}")
_PENDING_ERRORS = {"authorization_pending", "slow_down"}
_REVOKED_ERRORS = {"invalid_grant", "invalid_token", "invalid_client", "unauthorized_client", "deleted_client"}


class GoogleOAuthError(Exception):
    def __init__(self, error: str, status: int = 0):
        super().__init__(error)
        self.error = error
        self.status = status


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=20.0)


def _error_code(resp: httpx.Response) -> str:
    try:
        data = resp.json()
    except Exception:
        return ""
    if isinstance(data, dict):
        return str(data.get("error") or "")[:80]
    return ""


def verification_url_from(payload: Dict[str, Any]) -> str:
    raw = str(payload.get("verification_url") or payload.get("verification_uri") or "").strip()
    if raw.startswith("https://www.google.com/device") or raw.startswith("https://accounts.google.com/"):
        return raw
    return DEVICE_VERIFICATION_URL


async def _post_form(url: str, data: Dict[str, str]) -> httpx.Response:
    async with _client() as client:
        return await client.post(url, data=data)


async def _get(url: str, *, token: str, params: Dict[str, str]) -> httpx.Response:
    async with _client() as client:
        return await client.get(url, headers={"Authorization": f"Bearer {token}"}, params=params)


async def _post_json(url: str, *, token: str, body: Dict[str, str]) -> httpx.Response:
    async with _client() as client:
        return await client.post(url, headers={"Authorization": f"Bearer {token}"}, json=body)


async def start_device_flow(client_id: str) -> Dict[str, Any]:
    try:
        resp = await _post_form(DEVICE_CODE_URL, {"client_id": client_id, "scope": DRIVE_FILE_SCOPE})
    except httpx.HTTPError as exc:
        raise GoogleOAuthError("network") from exc
    if resp.status_code != 200:
        raise GoogleOAuthError(_error_code(resp) or f"http_{resp.status_code}", resp.status_code)
    data = resp.json() or {}
    user_code = str(data.get("user_code") or "").strip()
    device_code = str(data.get("device_code") or "").strip()
    if not _USER_CODE.fullmatch(user_code) or not device_code or len(device_code) > 512:
        raise GoogleOAuthError("bad_code", resp.status_code)
    try:
        interval = max(5, int(data.get("interval") or 5))
    except (TypeError, ValueError):
        interval = 5
    try:
        expires = int(data.get("expires_in") or 1800)
    except (TypeError, ValueError):
        expires = 1800
    if expires < 60 or expires > 3600:
        expires = 1800
    return {
        "device_code": device_code,
        "user_code": user_code,
        "verification_url": verification_url_from(data),
        "expires_in": expires,
        "interval": interval,
    }


async def exchange_device_code(*, client_id: str, client_secret: str, device_code: str) -> Dict[str, Any]:
    """One poll of Google's token endpoint. Pending is not a failure: the person has not pressed Allow yet."""
    try:
        resp = await _post_form(
            OAUTH_EXCHANGE_URL,
            {
                "client_id": client_id,
                "client_secret": client_secret,
                "device_code": device_code,
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            },
        )
    except httpx.HTTPError:
        return {"status": "pending", "error": "authorization_pending"}
    if resp.status_code == 200:
        data = resp.json() or {}
        access = str(data.get("access_token") or "")
        refresh = str(data.get("refresh_token") or "")
        if not access or not refresh:
            return {"status": "denied", "error": "no_refresh_token"}
        return {"status": "ok", "access_token": access, "refresh_token": refresh}
    error = _error_code(resp) or ("authorization_pending" if resp.status_code == 428 else f"http_{resp.status_code}")
    if error in _PENDING_ERRORS:
        return {"status": "pending", "error": error}
    return {"status": "denied", "error": error}


async def refresh_access_token(*, client_id: str, client_secret: str, refresh_token: str) -> Dict[str, Any]:
    try:
        resp = await _post_form(
            OAUTH_EXCHANGE_URL,
            {"client_id": client_id, "client_secret": client_secret, "refresh_token": refresh_token, "grant_type": "refresh_token"},
        )
    except httpx.HTTPError:
        return {"status": "unavailable", "error": "network"}
    if resp.status_code == 200:
        access = str((resp.json() or {}).get("access_token") or "")
        if not access:
            return {"status": "unavailable", "error": "no_access_token"}
        return {"status": "ok", "access_token": access}
    error = _error_code(resp)
    if error in _REVOKED_ERRORS or resp.status_code == 401:
        return {"status": "revoked", "error": error or "invalid_grant"}
    return {"status": "unavailable", "error": error or f"http_{resp.status_code}"}


async def account_email(access_token: str) -> Optional[str]:
    """The Drive account email. drive.file may call about.get; a miss does not undo the grant."""
    try:
        resp = await _get(DRIVE_ABOUT_URL, token=access_token, params={"fields": "user(emailAddress)"})
    except httpx.HTTPError:
        return None
    if resp.status_code != 200:
        return None
    email = str(((resp.json() or {}).get("user") or {}).get("emailAddress") or "").strip()
    if not email or "@" not in email or len(email) > 320:
        return None
    return email


async def find_or_create_corpus_folder(access_token: str) -> tuple[str, str]:
    """The app's own 'SIKANDER AI Corpus' folder, or a new one at the Drive root."""
    query = f"name = '{CORPUS_FOLDER_NAME}' and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
    try:
        listed = await _get(
            DRIVE_FILES_URL,
            token=access_token,
            params={"q": query, "fields": "files(id,name)", "pageSize": "1", "supportsAllDrives": "true", "includeItemsFromAllDrives": "true"},
        )
    except httpx.HTTPError as exc:
        raise GoogleOAuthError("network") from exc
    if listed.status_code != 200:
        raise GoogleOAuthError(_error_code(listed) or f"http_{listed.status_code}", listed.status_code)
    files = (listed.json() or {}).get("files") or []
    if files and files[0].get("id"):
        return str(files[0]["id"]), str(files[0].get("name") or CORPUS_FOLDER_NAME)
    try:
        created = await _post_json(
            DRIVE_FILES_URL,
            token=access_token,
            body={"name": CORPUS_FOLDER_NAME, "mimeType": "application/vnd.google-apps.folder"},
        )
    except httpx.HTTPError as exc:
        raise GoogleOAuthError("network") from exc
    if created.status_code not in (200, 201):
        raise GoogleOAuthError(_error_code(created) or f"http_{created.status_code}", created.status_code)
    folder_id = str((created.json() or {}).get("id") or "")
    if not folder_id:
        raise GoogleOAuthError("no_folder_id", created.status_code)
    return folder_id, CORPUS_FOLDER_NAME
