"""
Archive target adapters (Amendment §19; Section 9A): google_drive, dropbox, onedrive,
s3_compatible, sftp, smb, local_path.

Every adapter implements the same small surface. Adapters never delete or overwrite: `put`
refuses when the key already exists (write-once is enforced here AND in the ledger). Client
libraries are imported lazily so the main stack starts without them; a missing dependency is a
per-target failure, never a service failure. These adapters are the only code that may talk to
internal/private storage hosts; they do not pass through the SSRF guard for externally
discovered URLs because their destinations are operator-configured.
"""

from __future__ import annotations

import hashlib
import io
import logging
import os
import pathlib
import posixpath
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

DRIVE_LIST_PAGE_SIZE = 200
FOLDER_MIME = "application/vnd.google-apps.folder"
_RELEASE_FOLDER_LOCK = "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end"
_cache_guard = threading.Lock()
_segment_locks: Dict[Tuple[str, str], threading.Lock] = {}
_segment_locks_guard = threading.Lock()
_redis_state: Dict[str, Any] = {"client": None, "failed": False}
_redis_state_guard = threading.Lock()


def _drive_q(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


def _created_sort_key(item: Dict[str, Any]) -> Tuple[datetime, str]:
    raw = str(item.get("createdTime") or "")
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        parsed = datetime.max.replace(tzinfo=timezone.utc)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return (parsed, str(item.get("id") or ""))


def _oldest(items: List[Dict[str, Any]]) -> Dict[str, Any]:
    return min(items, key=_created_sort_key)


def _segment_lock(parent: str, name: str) -> threading.Lock:
    key = (parent, name)
    with _segment_locks_guard:
        lock = _segment_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _segment_locks[key] = lock
        return lock


def _redis_folder_key(parent: str, name: str) -> str:
    digest = hashlib.sha256(f"{parent}\n{name}".encode()).hexdigest()
    return f"archive:drive-folder:{digest}"


def _shared_folder_redis():
    """Process-wide Redis client for cross-process folder locks. None when Redis cannot be reached."""
    with _redis_state_guard:
        if _redis_state["failed"]:
            return None
        if _redis_state["client"] is not None:
            return _redis_state["client"]
        try:
            import redis

            from scraper.config import settings

            client = redis.from_url(settings.REDIS_URL, socket_timeout=2, socket_connect_timeout=2)
            client.ping()
        except Exception as exc:
            _redis_state["failed"] = True
            logger.warning("drive folder lock: redis unavailable (%s); using the process lock", type(exc).__name__)
            return None
        _redis_state["client"] = client
        return client


class _RedisFolderLock:
    """Best-effort Redis lock around one parent+name. The process lock is always held outside this."""

    def __init__(self, client, parent: str, name: str):
        self.client = client
        self.key = _redis_folder_key(parent, name)
        self.token = uuid.uuid4().hex
        self.held = False

    def __enter__(self):
        if self.client is None:
            return self
        deadline = time.monotonic() + 30
        while True:
            try:
                ok = self.client.set(self.key, self.token, nx=True, ex=60)
            except Exception as exc:
                logger.warning("drive folder lock: redis error (%s); continuing with the process lock", type(exc).__name__)
                return self
            if ok:
                self.held = True
                return self
            if time.monotonic() >= deadline:
                logger.warning("drive folder lock: redis lock busy; continuing with the process lock")
                return self
            time.sleep(0.05)

    def __exit__(self, exc_type, exc, tb):
        if not self.held or self.client is None:
            return False
        try:
            self.client.eval(_RELEASE_FOLDER_LOCK, 1, self.key, self.token)
        except Exception as release_exc:
            logger.warning("drive folder lock: redis release failed (%s)", type(release_exc).__name__)
        return False


class ArchiveError(RuntimeError):
    pass


class ObjectExists(ArchiveError):
    """Write-once violation: the key is already present."""


class ArchiveAdapter:
    target_type = "base"

    def __init__(self, config: Dict[str, Any]):
        self.config = config
        self.root = (config.get("root") or config.get("root_path") or "").strip("/")

    def _key(self, key: str) -> str:
        key = key.strip("/")
        return posixpath.join(self.root, key) if self.root else key

    def put(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        raise NotImplementedError

    def exists(self, key: str) -> bool:
        raise NotImplementedError

    def size(self, key: str) -> Optional[int]:
        raise NotImplementedError

    def get(self, key: str) -> bytes:
        raise NotImplementedError

    def list(self, prefix: str) -> List[str]:
        raise NotImplementedError

    def ensure_tree(self, key: str) -> None:
        """Create parent folders where the backend needs them (no-op for object stores)."""
        return None

    def check(self) -> Dict[str, Any]:
        try:
            self.list("_index")
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)[:300]}


# --------------------------------------------------------------------------- local_path
class LocalPathAdapter(ArchiveAdapter):
    target_type = "local_path"

    def __init__(self, config: Dict[str, Any]):
        super().__init__(config)
        base = config.get("path") or config.get("root_path") or config.get("root")
        if not base:
            raise ArchiveError("local_path target requires 'path'")
        self.base = pathlib.Path(base)
        self.root = ""

    def _path(self, key: str) -> pathlib.Path:
        p = (self.base / key.strip("/")).resolve()
        if self.base.resolve() not in p.parents and p != self.base.resolve():
            raise ArchiveError("key escapes the archive root")
        return p

    def ensure_tree(self, key: str) -> None:
        self._path(key).parent.mkdir(parents=True, exist_ok=True)

    def put(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        p = self._path(key)
        if p.exists():
            raise ObjectExists(key)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".part")
        tmp.write_bytes(data)
        # O_EXCL-style: fail if someone wrote it meanwhile
        try:
            fd = os.open(p, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            tmp.unlink(missing_ok=True)
            raise ObjectExists(key)
        os.close(fd)
        os.replace(tmp, p)

    def exists(self, key: str) -> bool:
        return self._path(key).exists()

    def size(self, key: str) -> Optional[int]:
        p = self._path(key)
        return p.stat().st_size if p.exists() else None

    def get(self, key: str) -> bytes:
        return self._path(key).read_bytes()

    def list(self, prefix: str) -> List[str]:
        base = self._path(prefix)
        if not base.exists():
            return []
        return [str(p.relative_to(self.base)) for p in base.rglob("*") if p.is_file()]


# --------------------------------------------------------------------------- s3_compatible
class S3Adapter(ArchiveAdapter):
    target_type = "s3_compatible"

    def __init__(self, config: Dict[str, Any]):
        super().__init__(config)
        import boto3  # lazy

        self.bucket = config["bucket"]
        self.client = boto3.client(
            "s3",
            endpoint_url=config.get("endpoint") or None,
            aws_access_key_id=config.get("access_key"),
            aws_secret_access_key=config.get("secret_key"),
            region_name=config.get("region") or None,
        )

    def put(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        k = self._key(key)
        if self.exists(key):
            raise ObjectExists(key)
        self.client.put_object(Bucket=self.bucket, Key=k, Body=data, ContentType=content_type, IfNoneMatch="*")

    def exists(self, key: str) -> bool:
        return self.size(key) is not None

    def size(self, key: str) -> Optional[int]:
        try:
            head = self.client.head_object(Bucket=self.bucket, Key=self._key(key))
            return int(head["ContentLength"])
        except Exception:
            return None

    def get(self, key: str) -> bytes:
        return self.client.get_object(Bucket=self.bucket, Key=self._key(key))["Body"].read()

    def list(self, prefix: str) -> List[str]:
        out: List[str] = []
        paginator = self.client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=self.bucket, Prefix=self._key(prefix)):
            for obj in page.get("Contents", []):
                k = obj["Key"]
                out.append(k[len(self.root) + 1 :] if self.root and k.startswith(self.root + "/") else k)
        return out


# --------------------------------------------------------------------------- sftp
class SFTPAdapter(ArchiveAdapter):
    target_type = "sftp"

    def __init__(self, config: Dict[str, Any]):
        super().__init__(config)
        import paramiko  # lazy

        self.transport = paramiko.Transport((config["host"], int(config.get("port", 22))))
        if config.get("private_key"):
            pkey = paramiko.RSAKey.from_private_key(io.StringIO(config["private_key"]))
            self.transport.connect(username=config["user"], pkey=pkey)
        else:
            self.transport.connect(username=config["user"], password=config.get("password"))
        self.sftp = paramiko.SFTPClient.from_transport(self.transport)

    def ensure_tree(self, key: str) -> None:
        parts = self._key(key).split("/")[:-1]
        cur = ""
        for part in parts:
            cur = f"{cur}/{part}" if cur else part
            try:
                self.sftp.stat(cur)
            except IOError:
                self.sftp.mkdir(cur)

    def put(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        if self.exists(key):
            raise ObjectExists(key)
        self.ensure_tree(key)
        k = self._key(key)
        with self.sftp.open(k + ".part", "wb") as f:
            f.write(data)
        self.sftp.rename(k + ".part", k)

    def exists(self, key: str) -> bool:
        return self.size(key) is not None

    def size(self, key: str) -> Optional[int]:
        try:
            return int(self.sftp.stat(self._key(key)).st_size)
        except IOError:
            return None

    def get(self, key: str) -> bytes:
        with self.sftp.open(self._key(key), "rb") as f:
            return f.read()

    def list(self, prefix: str) -> List[str]:
        out: List[str] = []

        def walk(path: str, rel: str) -> None:
            try:
                for entry in self.sftp.listdir_attr(path):
                    p = f"{path}/{entry.filename}"
                    r = f"{rel}/{entry.filename}" if rel else entry.filename
                    import stat as st

                    if st.S_ISDIR(entry.st_mode):
                        walk(p, r)
                    else:
                        out.append(r)
            except IOError:
                return

        walk(self._key(prefix), prefix.strip("/"))
        return out


# --------------------------------------------------------------------------- smb
class SMBAdapter(ArchiveAdapter):
    target_type = "smb"

    def __init__(self, config: Dict[str, Any]):
        super().__init__(config)
        import smbclient  # lazy (smbprotocol)

        self.smbclient = smbclient
        self.server = config["server"]
        self.share = config["share"]
        smbclient.register_session(self.server, username=config.get("user"), password=config.get("password"))

    def _unc(self, key: str) -> str:
        return rf"\\{self.server}\{self.share}\{self._key(key).replace('/', chr(92))}"

    def ensure_tree(self, key: str) -> None:
        parent = posixpath.dirname(self._key(key))
        if parent:
            self.smbclient.makedirs(rf"\\{self.server}\{self.share}\{parent.replace('/', chr(92))}", exist_ok=True)

    def put(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        if self.exists(key):
            raise ObjectExists(key)
        self.ensure_tree(key)
        with self.smbclient.open_file(self._unc(key), mode="xb") as f:
            f.write(data)

    def exists(self, key: str) -> bool:
        return self.size(key) is not None

    def size(self, key: str) -> Optional[int]:
        try:
            return int(self.smbclient.stat(self._unc(key)).st_size)
        except Exception:
            return None

    def get(self, key: str) -> bytes:
        with self.smbclient.open_file(self._unc(key), mode="rb") as f:
            return f.read()

    def list(self, prefix: str) -> List[str]:
        out: List[str] = []
        base = self._unc(prefix)
        try:
            for root, _dirs, files in self.smbclient.walk(base):
                for fn in files:
                    full = root + "\\" + fn
                    share_prefix = "\\\\" + self.server + "\\" + self.share + "\\"
                    rel = full[len(share_prefix) :].replace("\\", "/")
                    if self.root and rel.startswith(self.root + "/"):
                        rel = rel[len(self.root) + 1 :]
                    out.append(rel)
        except Exception:
            return out
        return out


# --------------------------------------------------------------------------- dropbox
class DropboxAdapter(ArchiveAdapter):
    target_type = "dropbox"

    def __init__(self, config: Dict[str, Any]):
        super().__init__(config)
        import dropbox  # lazy

        self.dbx = dropbox.Dropbox(config["token"])
        self._dropbox = dropbox

    def _path(self, key: str) -> str:
        return "/" + self._key(key)

    def put(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        if self.exists(key):
            raise ObjectExists(key)
        self.dbx.files_upload(data, self._path(key), mode=self._dropbox.files.WriteMode.add, autorename=False, mute=True)

    def exists(self, key: str) -> bool:
        return self.size(key) is not None

    def size(self, key: str) -> Optional[int]:
        try:
            md = self.dbx.files_get_metadata(self._path(key))
            return int(getattr(md, "size", 0))
        except Exception:
            return None

    def get(self, key: str) -> bytes:
        _md, resp = self.dbx.files_download(self._path(key))
        return resp.content

    def list(self, prefix: str) -> List[str]:
        out: List[str] = []
        try:
            res = self.dbx.files_list_folder(self._path(prefix), recursive=True)
        except Exception:
            return out
        while True:
            for e in res.entries:
                if isinstance(e, self._dropbox.files.FileMetadata):
                    p = e.path_display.lstrip("/")
                    out.append(p[len(self.root) + 1 :] if self.root and p.startswith(self.root + "/") else p)
            if not res.has_more:
                break
            res = self.dbx.files_list_folder_continue(res.cursor)
        return out


# --------------------------------------------------------------------------- google_drive
def google_drive_credentials(config: Dict[str, Any]):
    """Either the operator's own Google sign-in (refresh token from the dashboard's Connect Google
    Drive button) or a service-account file/JSON; the refresh token wins when both are present."""
    import json

    refresh_token = config.get("refresh_token")
    if refresh_token:
        from google.oauth2.credentials import Credentials  # lazy

        if not (config.get("client_id") and config.get("client_secret")):
            raise ArchiveError("google_drive target with a refresh_token also needs client_id and client_secret")
        return Credentials(
            None,
            refresh_token=refresh_token,
            token_uri="https://oauth2.googleapis.com/token",
            client_id=config["client_id"],
            client_secret=config["client_secret"],
            scopes=[config.get("scope") or "https://www.googleapis.com/auth/drive.file"],
        )
    from google.oauth2 import service_account  # lazy

    creds_json = config.get("service_account_json")
    if not creds_json:
        raise ArchiveError("google_drive target requires a Google sign-in (Connect Google Drive) or service_account_json")
    info = json.loads(creds_json) if isinstance(creds_json, str) and creds_json.strip().startswith("{") else None
    if info is None:
        return service_account.Credentials.from_service_account_file(creds_json, scopes=["https://www.googleapis.com/auth/drive"])
    return service_account.Credentials.from_service_account_info(info, scopes=["https://www.googleapis.com/auth/drive"])


class GoogleDriveAdapter(ArchiveAdapter):
    """Google Drive through the Drive v3 API.

    Two ways to authenticate, chosen by the target configuration:

    * ``client_id`` + ``client_secret`` + ``refresh_token`` — an OAuth grant from the Google account
      that owns the folder. Files count against that account's own storage, which is what a personal
      (gmail.com) Drive needs: a service account has no storage quota of its own and Google refuses
      its uploads into a personal My Drive (``storageQuotaExceeded``).
    * ``service_account_json`` — for a Shared Drive of a Google Workspace domain the service account
      has been added to.

    Every call passes ``supportsAllDrives`` so a ``folder_id`` inside a Shared Drive works.

    Writes are ``files().create`` and, when a quarantined object or a duplicate folder is
    reconciled, ``files().update`` (addParents/removeParents). Nothing is permanently deleted.
    The web-client token (MAIN) and the device-flow token (FS) both grant ``drive.file``:
    list, get, create, and update stay inside files this app created. OAuth setup is unchanged.

    Folder get-or-create is serialized per parent id + name with a process lock and, when the
    target config sets ``redis_folder_lock`` (or passes ``folder_lock_redis``), a Redis lock.
    After create, the folder is listed again and the oldest createdTime wins so a raced
    duplicate is not the one later writes use.
    """

    target_type = "google_drive"

    def __init__(self, config: Dict[str, Any], *, service=None):
        super().__init__(config)
        self.root_folder_id = config.get("folder_id") or config.get("root_folder_id")
        if not self.root_folder_id:
            raise ArchiveError("google_drive target requires folder_id")
        self.service = service if service is not None else self._build_service(config)
        shared = config.get("_drive_folder_cache")
        if isinstance(shared, dict):
            self._folder_cache = shared
            self._folder_cache.setdefault("", self.root_folder_id)
        else:
            self._folder_cache: Dict[str, str] = {"": self.root_folder_id}

    @classmethod
    def _build_service(cls, config: Dict[str, Any]):
        from googleapiclient.discovery import build  # lazy

        return build("drive", "v3", credentials=google_drive_credentials(config), cache_discovery=False)

    def _folder_redis(self):
        injected = self.config.get("folder_lock_redis")
        if injected is not None:
            return injected
        if self.config.get("redis_folder_lock"):
            return _shared_folder_redis()
        return None

    def _list(self, **kwargs):
        return self.service.files().list(supportsAllDrives=True, includeItemsFromAllDrives=True, **kwargs).execute()

    def _list_all(self, q: str, fields: str) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        page = None
        for _ in range(10000):
            kwargs: Dict[str, Any] = {"q": q, "fields": fields, "pageSize": DRIVE_LIST_PAGE_SIZE}
            if page:
                kwargs["pageToken"] = page
            res = self._list(**kwargs)
            out.extend(res.get("files") or [])
            page = res.get("nextPageToken")
            if not page:
                break
        return out

    def _folders_named(self, parent: str, name: str) -> List[Dict[str, Any]]:
        q = (
            f"name = '{_drive_q(name)}' and '{_drive_q(parent)}' in parents "
            f"and mimeType = '{FOLDER_MIME}' and trashed = false"
        )
        return self._list_all(q, "nextPageToken, files(id,name,mimeType,createdTime,parents)")

    def _files_named(self, parent: str, name: str) -> List[Dict[str, Any]]:
        q = (
            f"name = '{_drive_q(name)}' and '{_drive_q(parent)}' in parents "
            f"and mimeType != '{FOLDER_MIME}' and trashed = false"
        )
        return self._list_all(q, "nextPageToken, files(id,name,mimeType,createdTime,md5Checksum,parents)")

    def _create_folder(self, parent: str, name: str) -> str:
        created = self.service.files().create(
            body={"name": name, "mimeType": FOLDER_MIME, "parents": [parent]},
            fields="id,createdTime",
            supportsAllDrives=True,
        ).execute()
        return created["id"]

    def _locked_get_or_create(self, parent: str, name: str, create: bool) -> Optional[str]:
        """Look up by name+parent, create under a lock, then pick the oldest folder if several exist."""
        with _segment_lock(parent, name):
            with _RedisFolderLock(self._folder_redis(), parent, name):
                matches = self._folders_named(parent, name)
                if matches:
                    return _oldest(matches)["id"]
                if not create:
                    return None
                created = self._create_folder(parent, name)
                matches = self._folders_named(parent, name)
                if not matches:
                    return created
                return _oldest(matches)["id"]

    def _folder_for(self, path: str, create: bool) -> Optional[str]:
        path = path.strip("/")
        if not path:
            return self.root_folder_id
        with _cache_guard:
            cached = self._folder_cache.get(path)
        if cached:
            return cached
        parent_path, _, name = path.rpartition("/")
        parent = self._folder_for(parent_path, create)
        if parent is None:
            return None
        fid = self._locked_get_or_create(parent, name, create)
        if fid is None:
            return None
        with _cache_guard:
            self._folder_cache[path] = fid
        return fid

    def ensure_subpath(self, parent_id: str, relative_dir: str) -> str:
        """Create each path segment under ``parent_id``. Empty ``relative_dir`` returns ``parent_id``."""
        current = parent_id
        for part in [p for p in (relative_dir or "").split("/") if p]:
            created = self._locked_get_or_create(current, part, True)
            if not created:
                raise ArchiveError(f"could not create folder {part}")
            current = created
        return current

    def list_children(self, folder_id: str) -> List[Dict[str, Any]]:
        """Direct children of an app-created folder: id, name, mimeType, createdTime, md5Checksum, parents."""
        q = f"'{_drive_q(folder_id)}' in parents and trashed = false"
        return self._list_all(q, "nextPageToken, files(id,name,mimeType,createdTime,md5Checksum,parents)")

    def move_item(self, file_id: str, *, add_parent: str, remove_parent: str = "") -> None:
        """Move an app-created file or folder. Does not delete or trash it."""
        kwargs: Dict[str, Any] = {"fileId": file_id, "supportsAllDrives": True, "fields": "id, parents"}
        if add_parent:
            kwargs["addParents"] = add_parent
        if remove_parent:
            kwargs["removeParents"] = remove_parent
        if "addParents" not in kwargs and "removeParents" not in kwargs:
            return
        self.service.files().update(**kwargs).execute()

    def file_ids_for_key(self, key: str) -> List[str]:
        """Every non-folder file id at ``key``, including copies that sit in a duplicate folder."""
        parts = [p for p in self._key(key).split("/") if p]
        if not parts:
            return []
        *dirs, filename = parts
        parents = [self.root_folder_id]
        for name in dirs:
            nxt: List[str] = []
            for parent in parents:
                nxt.extend(item["id"] for item in self._folders_named(parent, name))
            parents = nxt
            if not parents:
                return []
        ids: List[str] = []
        for parent in parents:
            ids.extend(item["id"] for item in self._files_named(parent, filename))
        return ids

    def move_key(self, src_key: str, dest_key: str) -> None:
        """Move every Drive file at ``src_key`` into the canonical folder for ``dest_key``.

        If the source path is already empty and the destination file sits in its canonical
        folder, an earlier run finished the Drive move before the ledger commit. That call
        succeeds without moving the file again.
        """
        ids = self.file_ids_for_key(src_key)
        dest = self._key(dest_key)
        folder, _, name = dest.rpartition("/")
        if not ids:
            parent = self._folder_for(folder, create=False)
            if parent and self._files_named(parent, name):
                return
            raise ArchiveError(f"missing {src_key}")
        parent = self._folder_for(folder, create=True)
        if not parent:
            raise ArchiveError(f"no folder for {dest_key}")
        for fid in ids:
            meta = self.service.files().get(fileId=fid, fields="parents", supportsAllDrives=True).execute()
            current = [p for p in (meta.get("parents") or []) if p and p != parent]
            if not current and parent in (meta.get("parents") or []):
                continue
            self.move_item(fid, add_parent=parent, remove_parent=",".join(current))

    def _file_id(self, key: str) -> Optional[str]:
        """File id in the canonical folder only. Copies in a duplicate folder are left for dedupe-plan."""
        k = self._key(key)
        folder, _, name = k.rpartition("/")
        parent = self._folder_for(folder, create=False)
        if parent is None:
            return None
        files = self._files_named(parent, name)
        return files[0]["id"] if files else None

    def ensure_tree(self, key: str) -> None:
        folder, _, _ = self._key(key).rpartition("/")
        self._folder_for(folder, create=True)

    def put(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        from googleapiclient.http import MediaIoBaseUpload

        if self.exists(key):
            raise ObjectExists(key)
        k = self._key(key)
        folder, _, name = k.rpartition("/")
        parent = self._folder_for(folder, create=True)
        media = MediaIoBaseUpload(io.BytesIO(data), mimetype=content_type, resumable=len(data) > 5 * 1024 * 1024)
        self.service.files().create(body={"name": name, "parents": [parent]}, media_body=media, fields="id", supportsAllDrives=True).execute()

    def exists(self, key: str) -> bool:
        return self._file_id(key) is not None

    def size(self, key: str) -> Optional[int]:
        fid = self._file_id(key)
        if fid is None:
            return None
        meta = self.service.files().get(fileId=fid, fields="size", supportsAllDrives=True).execute()
        return int(meta.get("size", 0))

    def get(self, key: str) -> bytes:
        fid = self._file_id(key)
        if fid is None:
            raise ArchiveError(f"missing {key}")
        return self.service.files().get_media(fileId=fid, supportsAllDrives=True).execute()

    def list(self, prefix: str) -> List[str]:
        out: List[str] = []
        start = self._folder_for(self._key(prefix), create=False)
        if start is None:
            return out

        def walk(folder_id: str, rel: str) -> None:
            page = None
            while True:
                res = self._list(q=f"'{folder_id}' in parents and trashed = false", fields="nextPageToken, files(id,name,mimeType)", pageToken=page, pageSize=200)
                for f in res.get("files", []):
                    r = f"{rel}/{f['name']}" if rel else f["name"]
                    if f["mimeType"] == "application/vnd.google-apps.folder":
                        walk(f["id"], r)
                    else:
                        out.append(r)
                page = res.get("nextPageToken")
                if not page:
                    break

        walk(start, prefix.strip("/"))
        return out


# --------------------------------------------------------------------------- onedrive (Microsoft Graph)
class OneDriveAdapter(ArchiveAdapter):
    target_type = "onedrive"

    def __init__(self, config: Dict[str, Any]):
        super().__init__(config)
        import httpx  # lazy

        self.token = config["token"]
        self.drive = config.get("drive_id")
        base = f"https://graph.microsoft.com/v1.0/drives/{self.drive}" if self.drive else "https://graph.microsoft.com/v1.0/me/drive"
        self.client = httpx.Client(base_url=base, headers={"Authorization": f"Bearer {self.token}"}, timeout=120)

    def _item(self, key: str) -> str:
        return f"/root:/{self._key(key)}"

    def put(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        if self.exists(key):
            raise ObjectExists(key)
        r = self.client.put(f"{self._item(key)}:/content?@microsoft.graph.conflictBehavior=fail", content=data, headers={"Content-Type": content_type})
        if r.status_code == 409:
            raise ObjectExists(key)
        r.raise_for_status()

    def exists(self, key: str) -> bool:
        return self.size(key) is not None

    def size(self, key: str) -> Optional[int]:
        r = self.client.get(self._item(key))
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return int(r.json().get("size", 0))

    def get(self, key: str) -> bytes:
        r = self.client.get(f"{self._item(key)}:/content", follow_redirects=True)
        r.raise_for_status()
        return r.content

    def list(self, prefix: str) -> List[str]:
        out: List[str] = []

        def walk(path: str, rel: str) -> None:
            r = self.client.get(f"/root:/{path}:/children")
            if r.status_code == 404:
                return
            r.raise_for_status()
            for item in r.json().get("value", []):
                rr = f"{rel}/{item['name']}" if rel else item["name"]
                if "folder" in item:
                    walk(f"{path}/{item['name']}", rr)
                else:
                    out.append(rr)

        walk(self._key(prefix), prefix.strip("/"))
        return out


ADAPTERS = {
    "local_path": LocalPathAdapter,
    "s3_compatible": S3Adapter,
    "sftp": SFTPAdapter,
    "smb": SMBAdapter,
    "dropbox": DropboxAdapter,
    "google_drive": GoogleDriveAdapter,
    "onedrive": OneDriveAdapter,
}


def build_adapter(target_type: str, config: Dict[str, Any]) -> ArchiveAdapter:
    if target_type not in ADAPTERS:
        raise ArchiveError(f"unknown archive target type {target_type}")
    return ADAPTERS[target_type](config)
