"""Async transfer engine: rclone copy -> checksum verification -> SQLite status.

Every file marked VERIFIED carries explicit proof (algorithm + hash). When the
two clouds share no hash algorithm (e.g. personal OneDrive ``quickxor`` vs
Google Drive ``md5``), the file is downloaded once to a short-lived local stage,
hashed locally at RAM/disk speed, uploaded to the destination, and deleted —
avoiding a second full network download during verification.
"""

from __future__ import annotations

import asyncio
import hashlib
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable

from ..config import OrganizationRules
from ..models import WORKSPACE_EXPORT_ALGO, ActionKind, ActionStatus, CloudItem, FileHashes, TransferAction
from ..rclone.backend import LAYOUT_MANIFEST, RcloneRepo
from .organizer import render_manifest
from .session import SessionStore


class VerificationError(Exception):
    pass


@dataclass
class TransferProgress:
    total_copies: int = 0
    verified: int = 0
    failed: int = 0
    pending: int = 0
    skipped: int = 0
    dup_verified: int = 0
    bytes_total: int = 0
    bytes_done: int = 0
    live_bytes: int = 0
    speed: float = 0.0
    eta_seconds: float | None = None
    current: list[str] = field(default_factory=list)
    paused: bool = False
    cancelled: bool = False
    finished: bool = False
    last_error: str | None = None
    manifest_written: bool = False

    @property
    def done_copies(self) -> int:
        return self.verified + self.failed

    @property
    def fraction(self) -> float:
        if self.bytes_total > 0:
            return min(1.0, (self.bytes_done + self.live_bytes) / self.bytes_total)
        return 1.0 if self.total_copies == 0 else self.done_copies / self.total_copies


ProgressCallback = Callable[[TransferProgress], None | Awaitable[None]]


def _compute_local_hashes(path: Path) -> FileHashes:
    """Compute sha256, md5, and sha1 in a single streaming pass over a local file."""
    sha256, md5, sha1 = hashlib.sha256(), hashlib.md5(), hashlib.sha1()
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            sha256.update(chunk)
            md5.update(chunk)
            sha1.update(chunk)
    return FileHashes(sha256=sha256.hexdigest(), md5=md5.hexdigest(), sha1=sha1.hexdigest())


def _merge_hashes(base: FileHashes, extra: FileHashes | None) -> FileHashes:
    if extra is None:
        return base
    return FileHashes(
        sha256=base.sha256 or extra.sha256,
        md5=base.md5 or extra.md5,
        quickxor=base.quickxor or extra.quickxor,
        sha1=base.sha1 or extra.sha1,
    )


async def verify_copy(
    action: TransferAction,
    source: RcloneRepo,
    target: RcloneRepo,
    *,
    dst: CloudItem | None = None,
    computed_source_hashes: FileHashes | None = None,
) -> tuple[str, str]:
    """Return (algorithm, hash) proving the destination equals the source, or raise."""
    if dst is None:
        dst = await target.stat_item(action.target_path)
    if dst is None:
        raise VerificationError("destination file missing after copy")
    if action.is_google_doc:
        if dst.size <= 0:
            raise VerificationError("exported Google Workspace document is empty")
        return WORKSPACE_EXPORT_ALGO, f"size:{dst.size}"
    if dst.size != action.size:
        raise VerificationError(f"size mismatch: source {action.size} B, destination {dst.size} B")

    src_hashes: FileHashes = _merge_hashes(action.source_hashes, computed_source_hashes)
    if not src_hashes.algorithms():
        src_item = await source.stat_item(action.source_path)
        src_hashes = src_item.hashes if src_item else FileHashes()

    common = src_hashes.common_algorithms(dst.hashes)
    if common:
        algo = common[0]
        if getattr(src_hashes, algo) != getattr(dst.hashes, algo):
            raise VerificationError(f"{algo} mismatch after copy")
        return algo, getattr(dst.hashes, algo)

    # Disjoint hash types (fallback when local staging was not used): stream the source.
    for algo in dst.hashes.algorithms():
        value = await source.hashsum(action.source_path, algo, download=True)
        if value:
            if value != getattr(dst.hashes, algo):
                raise VerificationError(f"{algo} mismatch after copy (computed from source stream)")
            return algo, value

    # Destination reports no hashes at all: stream both sides through sha256.
    src_value = src_hashes.sha256 or await source.hashsum(action.source_path, "sha256", download=True)
    dst_value = await target.hashsum(action.target_path, "sha256", download=True)
    if not src_value or not dst_value:
        raise VerificationError("no checksum could be computed for verification")
    if src_value != dst_value:
        raise VerificationError("sha256 mismatch after copy (streamed)")
    return "sha256", dst_value


class TransferEngine:
    def __init__(
        self,
        store: SessionStore,
        source: RcloneRepo,
        target: RcloneRepo,
        *,
        concurrency: int = 8,
        on_progress: ProgressCallback | None = None,
        rules: OrganizationRules | None = None,
    ) -> None:
        self.store = store
        self.source = source
        self.target = target
        self.concurrency = max(1, concurrency)
        self.on_progress = on_progress
        self.rules = rules or OrganizationRules()
        self.progress = TransferProgress()
        self._resume_event = asyncio.Event()
        self._resume_event.set()
        self._cancelled = False
        self._started = 0.0
        self._bytes_this_run = 0
        self._stage_dir: str | None = None
        self._observed_target_algos: set[str] | None = None

    # ---------------------------------------------------------------- controls

    def pause(self) -> None:
        self._resume_event.clear()
        self.progress.paused = True

    def resume(self) -> None:
        self._resume_event.set()
        self.progress.paused = False

    def cancel(self) -> None:
        self._cancelled = True
        self.progress.cancelled = True
        self._resume_event.set()

    @property
    def paused(self) -> bool:
        return not self._resume_event.is_set()

    # ---------------------------------------------------------------- progress

    def _refresh_counts(self) -> None:
        stats = self.store.progress_stats()
        p = self.progress
        p.total_copies = stats["total_copies"]
        p.verified = stats["verified"]
        p.failed = stats["failed"]
        p.pending = stats["pending"]
        p.skipped = stats["skipped"]
        p.dup_verified = stats["dup_verified"]
        p.bytes_total = stats["bytes_total"]
        p.bytes_done = stats["bytes_done"]

    async def _emit(self) -> None:
        p = self.progress
        elapsed = max(1e-6, time.monotonic() - self._started) if self._started else 0
        if elapsed:
            p.speed = (self._bytes_this_run + p.live_bytes) / elapsed
            remaining = max(0, p.bytes_total - p.bytes_done - p.live_bytes)
            p.eta_seconds = remaining / p.speed if p.speed > 0 else None
        if self.on_progress is not None:
            result = self.on_progress(p)
            if asyncio.iscoroutine(result):
                await result

    async def _poll_stats(self) -> None:
        while True:
            await asyncio.sleep(1.0)
            stats = await self.source.client.stats()
            live = 0
            for t in stats.get("transferring") or []:
                live += int(t.get("bytes") or 0)
            self.progress.live_bytes = live
            await self._emit()

    # ---------------------------------------------------------------- execution

    def _needs_staged_hash(self, action: TransferAction) -> bool:
        """True when source and target share no hash algorithm so direct cloud-to-cloud
        copy would otherwise force a second full download during verification."""
        if self._stage_dir is None or action.is_google_doc or action.size <= 0:
            return False
        if self.source.backend_type == "local":
            return False
        src_algos = set(action.source_hashes.algorithms())
        if not src_algos:
            return False
        dst_algos = (
            self._observed_target_algos
            if self._observed_target_algos is not None
            else set(self.target.conventions.hash_types)
        )
        if not dst_algos or (src_algos & dst_algos):
            return False
        try:
            free = shutil.disk_usage(self._stage_dir).free
        except OSError:
            return False
        # Leave ample headroom for concurrent staged files.
        return free > action.size * 2 + 512 * 1024 * 1024

    async def _copy_staged(self, action: TransferAction) -> FileHashes:
        """Download source once to temp stage, hash locally, upload with no-clobber, delete temp."""
        assert self._stage_dir is not None
        temp_name = f"{action.action_id}.tmp"
        temp_path = Path(self._stage_dir) / temp_name
        try:
            await self.source.client.copyfile(self.source.fs, action.source_path, self._stage_dir, temp_name)
            local_hashes = await asyncio.to_thread(_compute_local_hashes, temp_path)
            if self.target._supports_ignore_existing:
                await self.target.client.copyfile(
                    self._stage_dir, temp_name, self.target.fs, action.target_path, ignore_existing=True
                )
            else:
                await self.target.client.copyfile(self._stage_dir, temp_name, self.target.fs, action.target_path)
            return local_hashes
        finally:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass

    async def _copy_one(self, action: TransferAction) -> None:
        self.store.mark_in_progress(action.action_id)
        self.progress.current.append(action.source_path)
        await self._emit()
        try:
            local_hashes: FileHashes | None = None
            dst: CloudItem | None = None
            if action.attempts > 0:
                # A previous interrupted run may already have produced this file.
                existing = await self.target.stat_item(action.target_path)
                if existing is not None:
                    try:
                        algo, value = await verify_copy(action, self.source, self.target, dst=existing)
                    except VerificationError:
                        raise VerificationError(
                            "destination path is occupied by a different file; refusing to overwrite"
                        ) from None
                    dst = existing
                else:
                    if self._needs_staged_hash(action):
                        local_hashes = await self._copy_staged(action)
                    else:
                        await self.source.copy_to(
                            action.source_path, self.target, action.target_path, ignore_existing=True
                        )
            else:
                if self._needs_staged_hash(action):
                    local_hashes = await self._copy_staged(action)
                else:
                    await self.source.copy_to(
                        action.source_path, self.target, action.target_path, ignore_existing=True
                    )

            if dst is None:
                dst = await self.target.stat_item(action.target_path)
                if dst is not None and dst.hashes.algorithms():
                    self._observed_target_algos = set(dst.hashes.algorithms())
                try:
                    algo, value = await verify_copy(
                        action, self.source, self.target, dst=dst, computed_source_hashes=local_hashes
                    )
                except VerificationError as exc:
                    if dst is not None and "missing" not in str(exc):
                        raise VerificationError(
                            f"destination path is occupied by a different file (refusing to overwrite) or verification failed: {exc}"
                        ) from None
                    raise

            self.store.mark_verified(action.action_id, algo, value)
            self._bytes_this_run += max(0, action.size)
            self.progress.verified += 1
            self.progress.pending = max(0, self.progress.pending - 1)
            self.progress.bytes_done += max(0, action.size)
        except Exception as exc:  # noqa: BLE001 - every failure is recorded per file
            self.store.mark_failed(action.action_id, f"{type(exc).__name__}: {exc}")
            self.progress.last_error = f"{action.source_path}: {exc}"
            self.progress.failed += 1
            self.progress.pending = max(0, self.progress.pending - 1)
        finally:
            if action.source_path in self.progress.current:
                self.progress.current.remove(action.source_path)
            await self._emit()

    async def _verify_skip(self, action: TransferAction) -> None:
        """Confirm an exact duplicate really exists on the destination (enables cleanup)."""
        try:
            dst = await self.target.stat_item(action.dup_target_path or action.target_path)
            if dst is None:
                self.store.mark_dup_verified(action.action_id, False, None, None, "duplicate no longer at target")
                return
            basis = action.source_hashes.match(dst.hashes)
            if basis is None or dst.size != action.size:
                self.store.mark_dup_verified(action.action_id, False, None, None, "target duplicate changed")
                return
            self.store.mark_dup_verified(action.action_id, True, basis.value, getattr(dst.hashes, basis.value))
            self.progress.dup_verified += 1
        except Exception as exc:  # noqa: BLE001
            self.store.mark_dup_verified(action.action_id, False, None, None, f"{type(exc).__name__}: {exc}")

    async def run(self, *, retry_failed: bool = False) -> TransferProgress:
        self.store.ensure_indexes()
        self.store.reset_in_progress()
        if retry_failed:
            self.store.reset_failed_actions()
        self.store.set_state("transferring")
        self._started = time.monotonic()
        self._bytes_this_run = 0
        self._refresh_counts()
        await self._emit()

        pending = self.store.get_actions(ActionStatus.PENDING, kind=ActionKind.COPY)
        skips = [
            a for a in self.store.get_actions(ActionStatus.SKIPPED, kind=ActionKind.SKIP)
            if a.dup_target_path and not a.dup_verified
        ]
        queue: asyncio.Queue[TransferAction] = asyncio.Queue()
        for action in pending:
            queue.put_nowait(action)

        async def worker() -> None:
            while not self._cancelled:
                await self._resume_event.wait()
                if self._cancelled:
                    return
                try:
                    action = queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                await self._copy_one(action)

        poller = asyncio.create_task(self._poll_stats())
        with tempfile.TemporaryDirectory(prefix="cloudhop-stage-") as stage_dir:
            self._stage_dir = stage_dir
            try:
                await asyncio.gather(*(worker() for _ in range(self.concurrency)))
                if not self._cancelled:
                    sem = asyncio.Semaphore(self.concurrency)

                    async def check(a: TransferAction) -> None:
                        async with sem:
                            await self._verify_skip(a)

                    await asyncio.gather(*(check(a) for a in skips))
            finally:
                self._stage_dir = None
                poller.cancel()
                try:
                    await poller
                except asyncio.CancelledError:
                    pass

        self.progress.live_bytes = 0
        self._refresh_counts()
        if self._cancelled:
            self.store.set_state("cancelled")
        else:
            await self._write_manifest()
            self.store.set_state("transferred" if self.progress.failed == 0 else "partial")
            self.progress.finished = True
        await self._emit()
        return self.progress

    async def _write_manifest(self) -> None:
        plan = self.store.load_plan()
        if not (plan.layout and plan.layout.enabled and plan.target_profile):
            return
        rules = OrganizationRules(folders=dict(plan.layout.folders), extensions=dict(self.rules.extensions))
        data = render_manifest(
            rules, plan.target_profile.media_root, plan.target_profile.date_pattern,
            source_fs=plan.source_fs, plan_id=plan.plan_id,
        )
        try:
            await self.target.write_bytes(LAYOUT_MANIFEST, data)
            self.progress.manifest_written = True
        except Exception as exc:  # noqa: BLE001 - manifest is best-effort
            self.progress.last_error = f"could not write {LAYOUT_MANIFEST}: {exc}"
