"""Dry-run plan for duplicate Google Drive folders, and an opt-in merge.

    python -m scraper.storage.drive_dedupe dedupe-plan
    python -m scraper.storage.drive_dedupe dedupe-plan --apply
    python -m scraper.storage.drive_dedupe dedupe-plan --target google_drive

Duplicate folders are siblings with the same name. The oldest createdTime is canonical
(id breaks ties). Files are compared by relative path, name, and md5Checksum. ``--apply``
moves a file into the canonical folder only when that path is missing there and every copy
shares one md5. Same name with a different md5 is a conflict and is not moved. Nothing is
deleted. The default prints the plan and does not change Drive.

Listing and moving use files().list and files().update on app-created files (drive.file).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from scraper.storage.adapters import FOLDER_MIME

logger = logging.getLogger(__name__)


def _created_key(item: Dict[str, Any]):
    raw = str(item.get("createdTime") or "")
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        parsed = datetime.max.replace(tzinfo=timezone.utc)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return (parsed, str(item.get("id") or item.get("file_id") or ""))


def _is_folder(item: Dict[str, Any]) -> bool:
    return item.get("mimeType") == FOLDER_MIME


def _walk_folders(adapter, folder_id: str, seen: set) -> List[Dict[str, Any]]:
    if folder_id in seen:
        return []
    seen.add(folder_id)
    found: List[Dict[str, Any]] = []
    for child in adapter.list_children(folder_id):
        if not _is_folder(child):
            continue
        found.append(
            {
                "id": child["id"],
                "name": child["name"],
                "parent_id": folder_id,
                "createdTime": child.get("createdTime"),
            }
        )
        found.extend(_walk_folders(adapter, child["id"], seen))
    return found


def _index_files(adapter, folder_id: str, prefix: str, tree_id: str, out: List[Dict[str, Any]], seen: set) -> None:
    if folder_id in seen:
        return
    seen.add(folder_id)
    for child in adapter.list_children(folder_id):
        rel = f"{prefix}/{child['name']}" if prefix else child["name"]
        if _is_folder(child):
            _index_files(adapter, child["id"], rel, tree_id, out, seen)
            continue
        out.append(
            {
                "relative_path": rel,
                "dest_relative_dir": prefix,
                "name": child["name"],
                "md5": child.get("md5Checksum"),
                "file_id": child["id"],
                "source_folder_id": folder_id,
                "tree_id": tree_id,
                "createdTime": child.get("createdTime"),
            }
        )


def _public_file(row: Dict[str, Any], action: str) -> Dict[str, Any]:
    return {
        "relative_path": row["relative_path"],
        "name": row["name"],
        "md5": row["md5"],
        "file_id": row["file_id"],
        "source_folder_id": row["source_folder_id"],
        "dest_relative_dir": row["dest_relative_dir"],
        "action": action,
    }


def _actions_for_path(occurrences: List[Dict[str, Any]], canonical_id: str) -> List[Dict[str, Any]]:
    md5s = {row["md5"] for row in occurrences}
    conflict = len(occurrences) > 1 and (None in md5s or len(md5s) > 1)
    ordered = sorted(occurrences, key=lambda row: (row["relative_path"], row["file_id"]))
    if conflict:
        return [_public_file(row, "conflict") for row in ordered]
    canonical_ones = [row for row in occurrences if row["tree_id"] == canonical_id]
    keeper = sorted(canonical_ones or occurrences, key=_created_key)[0]
    actions = []
    for row in ordered:
        if row["file_id"] == keeper["file_id"]:
            action = "keep" if row["tree_id"] == canonical_id else "move"
        else:
            action = "skip_same_md5"
        actions.append(_public_file(row, action))
    return actions


def _file_actions(adapter, canonical_id: str, tree_ids: List[str]) -> List[Dict[str, Any]]:
    indexed: List[Dict[str, Any]] = []
    for tree_id in tree_ids:
        _index_files(adapter, tree_id, "", tree_id, indexed, set())
    by_path: Dict[str, List[Dict[str, Any]]] = {}
    for row in indexed:
        by_path.setdefault(row["relative_path"], []).append(row)
    actions: List[Dict[str, Any]] = []
    for path in sorted(by_path):
        actions.extend(_actions_for_path(by_path[path], canonical_id))
    return actions


def build_dedupe_plan(adapter) -> Dict[str, Any]:
    """List duplicate sibling folders and the per-file merge plan. Does not change Drive."""
    folders = _walk_folders(adapter, adapter.root_folder_id, set())
    grouped: Dict[tuple, List[Dict[str, Any]]] = {}
    for folder in folders:
        grouped.setdefault((folder["parent_id"], folder["name"]), []).append(folder)
    groups = []
    for (parent_id, name) in sorted(grouped):
        members = grouped[(parent_id, name)]
        if len(members) < 2:
            continue
        ordered = sorted(members, key=_created_key)
        canonical = ordered[0]
        tree_ids = [member["id"] for member in ordered]
        groups.append(
            {
                "parent_id": parent_id,
                "name": name,
                "canonical_id": canonical["id"],
                "canonical_created": canonical.get("createdTime"),
                "duplicate_ids": tree_ids[1:],
                "files": _file_actions(adapter, canonical["id"], tree_ids),
            }
        )
    return {"apply": False, "groups": groups}


def apply_dedupe_plan(adapter, plan: Dict[str, Any]) -> Dict[str, Any]:
    """Move files whose action is ``move``. Conflicts and identical copies stay where they are."""
    moved = 0
    errors: List[Dict[str, str]] = []
    for group in plan.get("groups") or []:
        for row in group.get("files") or []:
            if row.get("action") != "move":
                continue
            try:
                dest_parent = adapter.ensure_subpath(group["canonical_id"], row.get("dest_relative_dir") or "")
                adapter.move_item(row["file_id"], add_parent=dest_parent, remove_parent=row["source_folder_id"])
                moved += 1
                logger.info(
                    "dedupe-plan: moved %s (%s) into %s",
                    row["relative_path"],
                    row["file_id"],
                    group["canonical_id"],
                )
            except Exception as exc:
                errors.append({"file_id": row.get("file_id") or "", "error": str(exc)[:300]})
                logger.warning("dedupe-plan: move %s failed: %s", row.get("file_id"), exc)
    plan["apply"] = True
    plan["moved"] = moved
    plan["errors"] = errors
    return plan


def _log_plan(plan: Dict[str, Any], *, apply: bool) -> None:
    file_rows = sum(len(group.get("files") or []) for group in plan.get("groups") or [])
    logger.info(
        "dedupe-plan: %s duplicate folder groups, %s file rows, apply=%s",
        len(plan.get("groups") or []),
        file_rows,
        apply,
    )
    if apply:
        return
    for group in plan.get("groups") or []:
        for row in group.get("files") or []:
            logger.info(
                "dedupe-plan dry-run: %s %s md5=%s action=%s canonical=%s",
                group["name"],
                row["relative_path"],
                row.get("md5"),
                row["action"],
                group["canonical_id"],
            )


async def _plans_for_targets(target_name: str, apply: bool) -> Dict[str, Any]:
    from sqlalchemy import select

    from scraper.database import SessionLocal
    from scraper.models import ArchiveTarget
    from scraper.storage.adapters import build_adapter
    from scraper.storage.archive import target_config

    async with SessionLocal() as db:
        q = select(ArchiveTarget).where(ArchiveTarget.enabled.is_(True), ArchiveTarget.target_type == "google_drive")
        if target_name:
            q = q.where(ArchiveTarget.name == target_name)
        targets = list((await db.execute(q)).scalars().all())
    reports = []
    for target in targets:
        cfg = target_config(target)
        try:
            adapter = await asyncio.to_thread(build_adapter, "google_drive", cfg)
        except Exception as exc:
            logger.warning("dedupe-plan: %s adapter failed (%s)", target.name, type(exc).__name__)
            reports.append({"target": target.name, "error": type(exc).__name__})
            continue
        plan = build_dedupe_plan(adapter)
        if apply:
            apply_dedupe_plan(adapter, plan)
        _log_plan(plan, apply=apply)
        reports.append({"target": target.name, "plan": plan})
    return {"apply": apply, "targets": reports}


def main(argv: Optional[List[str]] = None, *, adapter=None) -> int:
    parser = argparse.ArgumentParser(description="List duplicate Drive folders and the per-file merge plan. Dry-run unless --apply.")
    parser.add_argument("command", choices=["dedupe-plan"])
    parser.add_argument("--apply", action="store_true", help="Move unique files into the oldest folder. Default changes nothing.")
    parser.add_argument("--target", default="", help="Archive target name. Default: every enabled google_drive target.")
    args = parser.parse_args(argv)
    if adapter is not None:
        plan = build_dedupe_plan(adapter)
        if args.apply:
            apply_dedupe_plan(adapter, plan)
        else:
            _log_plan(plan, apply=False)
        print(json.dumps(plan, indent=2, sort_keys=True))
        return 1 if plan.get("errors") else 0
    payload = asyncio.run(_plans_for_targets(args.target, args.apply))
    print(json.dumps(payload, indent=2, sort_keys=True, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
