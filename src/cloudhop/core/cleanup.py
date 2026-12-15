"""Verified-only, folder-level source cleanup.

HARD SAFETY INVARIANT: a source file is deleted only if its destination copy is
checksum-verified, or it is an exact-hash duplicate that was verified to exist
on the destination. Everything else inside a selected folder is protected.
Eligibility is re-read from the session database at execution time; the UI's
view is never trusted.
"""

from __future__ import annotations

import asyncio
import posixpath
from collections import defaultdict
from dataclasses import dataclass, field

from ..models import WORKSPACE_EXPORT_ALGO, ActionStatus, CleanupFolderNode, TransferAction
from ..rclone.backend import RcloneRepo
from .session import SessionStore


def is_cleanup_eligible(action: TransferAction) -> bool:
    if action.status is ActionStatus.VERIFIED:
        return bool(action.verified_hash) and action.verified_algorithm not in (None, WORKSPACE_EXPORT_ALGO)
    if action.status is ActionStatus.SKIPPED:
        return bool(action.dup_verified and action.dup_target_path and action.verified_hash)
    return False


def protection_reason(action: TransferAction) -> str:
    if action.status is ActionStatus.VERIFIED and action.verified_algorithm == WORKSPACE_EXPORT_ALGO:
        return "Google Workspace doc exported (not byte-identical)"
    if action.status is ActionStatus.SKIPPED and not action.dup_target_path:
        return "skipped without copy"
    if action.status is ActionStatus.SKIPPED:
        return "target duplicate not verified"
    return {
        ActionStatus.PENDING: "not transferred yet",
        ActionStatus.IN_PROGRESS: "transfer in progress",
        ActionStatus.FAILED: "transfer failed",
    }.get(action.status, "")


def _folder_keys(folder: str, granular: bool) -> list[str]:
    if not folder:
        return [""]
    parts = folder.split("/")
    if not granular:
        return [parts[0]]
    return ["/".join(parts[: i + 1]) for i in range(len(parts))]


def build_cleanup_tree(actions: list[TransferAction], *, granular: bool = False) -> list[CleanupFolderNode]:
    """Aggregate per-folder counts. Top-level mode groups by first segment;
    granular mode lists every folder (counts include its subfolders)."""
    nodes: dict[str, CleanupFolderNode] = defaultdict(lambda: CleanupFolderNode(path=""))
    for action in actions:
        if action.status is ActionStatus.CLEANED_UP:
            continue
        eligible = is_cleanup_eligible(action)
        for key in _folder_keys(action.source_folder, granular):
            node = nodes[key]
            node.path = key
            node.total += 1
            if eligible:
                node.deletable += 1
                node.deletable_bytes += max(0, action.size)
                if action.status is ActionStatus.VERIFIED:
                    node.verified += 1
                else:
                    node.dup_verified += 1
            else:
                node.protected += 1
    return sorted(nodes.values(), key=lambda n: (n.path != "", n.path.lower()))


def _in_folder(action: TransferAction, folder: str, granular: bool) -> bool:
    if folder == "":
        # "(root files)": only files directly in the root.
        return action.source_folder == ""
    return action.source_path.startswith(folder + "/")


@dataclass
class CleanupResult:
    deleted: list[str] = field(default_factory=list)
    protected: list[tuple[str, str]] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


async def execute_cleanup(
    store: SessionStore,
    source: RcloneRepo,
    folders: list[str],
    *,
    use_trash: bool = True,
    granular: bool = False,
    dry_run: bool = False,
    concurrency: int = 8,
) -> CleanupResult:
    result = CleanupResult()
    if not folders:
        return result
    fresh = store.get_actions()  # re-read: never trust the UI's copy
    trash_tag = f"cloudhop-{store.plan_id}"
    seen: set[str] = set()
    to_delete: list[TransferAction] = []
    for action in fresh:
        if action.action_id in seen or action.status is ActionStatus.CLEANED_UP:
            continue
        if not any(_in_folder(action, f, granular) for f in folders):
            continue
        seen.add(action.action_id)
        if not is_cleanup_eligible(action):
            result.protected.append((action.source_path, protection_reason(action)))
            continue
        if dry_run:
            result.deleted.append(action.source_path)
            continue
        to_delete.append(action)

    if to_delete:
        sem = asyncio.Semaphore(max(1, concurrency))

        async def delete_one(action: TransferAction) -> None:
            async with sem:
                try:
                    note = await source.delete_file(action.source_path, use_trash=use_trash, trash_tag=trash_tag)
                    store.mark_cleaned_up(action.action_id)
                    result.deleted.append(action.source_path)
                    if note and note not in result.notes and not note.startswith("moved to .cloudhop"):
                        result.notes.append(note)
                except Exception as exc:  # noqa: BLE001
                    result.failed.append((action.source_path, f"{type(exc).__name__}: {exc}"))

        await asyncio.gather(*(delete_one(a) for a in to_delete))
    if source.backend_type == "local" and use_trash and result.deleted and not dry_run:
        result.notes.append(
            f"local files moved to {posixpath.join('.cloudhop', 'trash', trash_tag)} inside the source folder"
        )
    return result
