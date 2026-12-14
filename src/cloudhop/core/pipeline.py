"""Glue shared by the TUI and the CLI: client selection, repo resolution, scanning."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from ..config import load_config
from ..models import CloudItem
from ..rclone.backend import (
    CliRcloneClient,
    DaemonRcloneClient,
    LocalPythonClient,
    RcloneClient,
    RcloneRepo,
    RepoSpec,
    is_missing_dir_error,
)
from ..rclone.runner import RcloneError
from ..rclone.conventions import display_name
from ..rclone.runner import RemoteInfo, find_rclone, is_remote_spec, list_remotes, remote_name
from .media import pair_sidecars, parse_takeout_json, resolve_capture_date, takeout_parent_name
from .organizer import parse_manifest


def make_client(*, binary: str | None = None, prefer_daemon: bool | None = None) -> RcloneClient:
    """rclone rcd when available (fast path), CLI otherwise; pure-Python fallback without rclone."""
    cfg = load_config()
    binary = binary or find_rclone()
    if binary is None:
        return LocalPythonClient()
    use_daemon = cfg.use_daemon if prefer_daemon is None else prefer_daemon
    return DaemonRcloneClient(binary) if use_daemon else CliRcloneClient(binary)


async def resolve_spec(spec: str, label: str, *, remotes: list[RemoteInfo] | None = None) -> RepoSpec:
    """Turn ``onedrive:Pictures`` or ``C:\\Users\\me\\Folder`` into a RepoSpec with its backend type."""
    spec = spec.strip()
    if not is_remote_spec(spec):
        path = Path(spec).expanduser()
        return RepoSpec(label=label, fs=str(path), backend_type="local", display=f"Local: {path}")
    name = remote_name(spec) or ""
    if remotes is None:
        binary = find_rclone()
        remotes = await list_remotes(binary) if binary else []
    rtype = next((r.type for r in remotes if r.name == name), "unknown")
    return RepoSpec(label=label, fs=spec, backend_type=rtype, display=f"{display_name(rtype)}: {spec}")


@dataclass
class ScanResult:
    repo: RcloneRepo
    items: list[CloudItem] = field(default_factory=list)
    manifest: dict[str, Any] | None = None
    about: dict[str, Any] | None = None
    takeout_dates: int = 0
    error: str | None = None

    @property
    def total_bytes(self) -> int:
        return sum(max(0, i.size) for i in self.items)


async def enrich_capture_dates(repo: RcloneRepo, items: list[CloudItem], *, limit: int = 2000) -> int:
    """Read Takeout JSON sidecars (small, in-memory ``rclone cat``) and resolve capture dates."""
    pairs = pair_sidecars(items)
    by_id = {i.item_id: i for i in items}
    takeout_for_parent: dict[str, CloudItem] = {}
    for sidecar_id, parent_id in pairs.items():
        sidecar = by_id[sidecar_id]
        if takeout_parent_name(sidecar.name) and 0 < sidecar.size < 1_000_000:
            takeout_for_parent.setdefault(parent_id, sidecar)

    dates: dict[str, Any] = {}
    sem = asyncio.Semaphore(8)

    async def read(parent_id: str, sidecar: CloudItem) -> None:
        async with sem:
            try:
                dates[parent_id] = parse_takeout_json(await repo.read_bytes(sidecar.path))
            except Exception:  # noqa: BLE001 - a bad sidecar only loses a date hint
                dates[parent_id] = None

    selected = list(takeout_for_parent.items())[: max(0, limit)]
    await asyncio.gather(*(read(pid, sc) for pid, sc in selected))
    for item in items:
        resolve_capture_date(item, dates.get(item.item_id))
    return sum(1 for v in dates.values() if v)


async def scan_repository(
    repo: RcloneRepo,
    *,
    on_status: Callable[[str], None] | None = None,
    takeout_limit: int | None = None,
) -> ScanResult:
    def status(msg: str) -> None:
        if on_status:
            on_status(msg)

    result = ScanResult(repo=repo)
    try:
        status("listing files (rclone lsjson --hash)…")
        # A destination folder that doesn't exist yet is simply empty.
        result.items = await repo.list_items(allow_missing=repo.spec.label == "target")
        if not result.items and repo.spec.label == "target":
            status("destination folder is empty or new (it will be created)")
        status(f"{len(result.items)} files listed; reading .cloudhop/layout.json…")
        result.manifest = parse_manifest(await repo.read_layout_manifest())
        status("resolving capture dates…")
        limit = load_config().takeout_json_reads if takeout_limit is None else takeout_limit
        result.takeout_dates = await enrich_capture_dates(repo, result.items, limit=limit)
        try:
            result.about = await repo.about()
        except Exception:  # noqa: BLE001 - quota is informational
            result.about = None
        status(f"done: {len(result.items)} files")
    except Exception as exc:  # noqa: BLE001
        result.error = f"{type(exc).__name__}: {exc}"
        if isinstance(exc, RcloneError) and is_missing_dir_error(exc):
            result.error = f"folder {repo.fs} not found.{await repo.missing_folder_hint()}"
        status(f"error: {result.error}")
    return result
