from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from cloudhop.core.cleanup import build_cleanup_tree, execute_cleanup, is_cleanup_eligible
from cloudhop.core.comparator import build_plan, find_duplicates
from cloudhop.core.pipeline import scan_repository
from cloudhop.core.reports import render_duplicates_markdown, render_summary_markdown, save_reports
from cloudhop.core.session import SessionStore, list_sessions
from cloudhop.core.transfer import TransferEngine, verify_copy
from cloudhop.models import (
    WORKSPACE_EXPORT_ALGO,
    ActionKind,
    ActionStatus,
    CloudItem,
    DuplicatePolicy,
    DuplicateScope,
    FileHashes,
    MatchBasis,
    PlanOptions,
    TransferAction,
)
from cloudhop.rclone.backend import LocalPythonClient, RcloneError, RcloneRepo, RepoSpec


def repos(od: Path, gd: Path, client=None):
    client = client or LocalPythonClient()
    return (
        RcloneRepo(RepoSpec("source", str(od), "local"), client),
        RcloneRepo(RepoSpec("target", str(gd), "local"), client),
    )


async def make_plan(od, gd, client=None, options=None):
    s, t = repos(od, gd, client)
    rs, rt = await asyncio.gather(scan_repository(s), scan_repository(t))
    assert rs.error is None and rt.error is None
    plan = build_plan(
        rs.items, rt.items, source_fs=s.fs, target_fs=t.fs, source_type="local", target_type="local",
        options=options or PlanOptions(), target_manifest=rt.manifest,
    )
    return s, t, plan


def by_source(plan):
    return {a.source_path: a for a in plan.actions}


# --------------------------------------------------------------------------- planning


async def test_demo_plan_respects_destination_structure(sandbox):
    od, gd = sandbox
    _, _, plan = await make_plan(od, gd)
    a = by_source(plan)
    assert plan.target_profile.media_root == "Google Photos"
    assert plan.target_profile.date_pattern == "{YYYY}/{MM}"
    # app-managed -> target media root/date pattern
    assert a["Pictures/Camera Roll/2024/06/VID_20240601_120000.mp4"].target_path == \
        "Google Photos/2024/06/VID_20240601_120000.mp4"
    # Takeout JSON capture date wins over the (recent) file modification time
    assert a["Takeout/Google Photos/Photos from 2019/IMG_0042.jpg"].target_path == "Google Photos/2019/07/IMG_0042.jpg"
    assert a["Takeout/Google Photos/Photos from 2019/IMG_0042(1).jpg"].target_path == \
        "Google Photos/2019/08/IMG_0042(1).jpg"
    # curated album preserved
    assert a["Pictures/Trips/Kyoto 2025/kyoto_temple.jpg"].target_path == \
        "Google Photos/Albums/Trips/Kyoto 2025/kyoto_temple.jpg"
    # sidecars follow their parent into the exact same folder
    assert a["Pictures/Trips/Kyoto 2025/kyoto_temple.xmp"].target_path == \
        "Google Photos/Albums/Trips/Kyoto 2025/kyoto_temple.xmp"
    assert a["Takeout/Google Photos/Photos from 2019/IMG_0042.jpg(1).json"].target_path == \
        "Google Photos/2019/08/IMG_0042.jpg(1).json"
    # name collision with a different file already at the destination -> collision-safe rename,
    # and the app-managed original gets the first free name.
    assert a["Pictures/Camera Roll/2024/05/IMG_20240512_101500.jpg"].target_path == \
        "Google Photos/2024/05/IMG_20240512_101500 (2).jpg"
    assert a["Desktop/Backup/IMG_20240512_101500.jpg"].target_path == \
        "Google Photos/2024/05/IMG_20240512_101500 (3).jpg"
    # the project is moved intact, media inside it included
    assert a["Projects/my-app/assets/logo.png"].target_path == "02_Work_and_Projects/my-app/assets/logo.png"
    assert a["Projects/my-app/.git/HEAD"].target_path == "02_Work_and_Projects/my-app/.git/HEAD"
    # unified layout + sanitization
    assert a["Documents/Budget #2 (100% final).xlsx"].target_path == "01_Documents/2024/Budget _2 (100_ final).xlsx"
    assert a["CON.txt"].target_path == "01_Documents/2023/_CON.txt"
    assert a["Downloads/setup.exe"].target_path == "05_Apps_and_Installers/setup.exe"


async def test_duplicate_clusters_and_skip_policy(sandbox):
    od, gd = sandbox
    _, _, plan = await make_plan(od, gd)
    scopes = {c.scope for c in plan.clusters}
    assert scopes == {DuplicateScope.CROSS_REPO, DuplicateScope.SOURCE_INTERNAL, DuplicateScope.TARGET_INTERNAL}
    cross = next(c for c in plan.clusters if c.scope is DuplicateScope.CROSS_REPO)
    assert {m.repo for m in cross.members} == {"source", "target"}
    assert cross.basis is MatchBasis.SHA256
    skip = by_source(plan)["Pictures/Camera Roll/2023/12/IMG_20231224_200000.jpg"]
    assert skip.kind is ActionKind.SKIP and skip.dup_target_path == "Google Photos/2023/12/IMG_20231224_200000.jpg"
    assert skip.cluster_id == cross.cluster_id


async def test_transfer_all_policy_copies_duplicates_safely(sandbox):
    od, gd = sandbox
    _, _, plan = await make_plan(od, gd, options=PlanOptions(duplicate_policy=DuplicatePolicy.TRANSFER_ALL))
    a = by_source(plan)["Pictures/Camera Roll/2023/12/IMG_20231224_200000.jpg"]
    assert a.kind is ActionKind.COPY
    assert a.target_path == "Google Photos/2023/12/IMG_20231224_200000 (2).jpg"
    assert len(plan.clusters) == 3  # still flagged for review


async def test_unsorted_mode_and_overrides(sandbox):
    od, gd = sandbox
    opts = PlanOptions(organize_loose_media_by_date=False, unified_layout=False,
                       target_media_root="Media", target_date_pattern="{YYYY}")
    _, _, plan = await make_plan(od, gd, options=opts)
    a = by_source(plan)
    assert plan.target_profile.detected_from == "override"
    assert a["Downloads/photo_from_friend.jpg"].target_path == "Media/Unsorted/Downloads/photo_from_friend.jpg"
    assert a["Pictures/Camera Roll/2024/06/VID_20240601_120000.mp4"].target_path == \
        "Media/2024/VID_20240601_120000.mp4"
    assert a["Downloads/setup.exe"].target_path == "Downloads/setup.exe"


def test_cross_hash_fallback_marks_likely_duplicates():
    src = CloudItem("s1", "Camera Roll/IMG_1.jpg", 100, hashes=FileHashes(quickxor="q1"), repo="source")
    tgt = CloudItem("t1", "Google Photos/IMG_1.jpg", 100, hashes=FileHashes(md5="m1"), repo="target")
    other = CloudItem("t2", "Google Photos/IMG_1 copy.jpg", 100, hashes=FileHashes(md5="m2"), repo="target")
    clusters = find_duplicates([src], [tgt, other])
    assert len(clusters) == 1
    assert clusters[0].basis is MatchBasis.SIZE_AND_NAME
    assert clusters[0].scope is DuplicateScope.CROSS_REPO
    # Same name+size but a shared algorithm disagrees -> not a duplicate.
    a = CloudItem("a", "x/IMG_2.jpg", 50, hashes=FileHashes(md5="1"), repo="source")
    b = CloudItem("b", "y/IMG_2.jpg", 50, hashes=FileHashes(md5="2"), repo="target")
    assert find_duplicates([a], [b]) == []


def test_skipped_parent_skips_sidecar_and_protects_it():
    h = FileHashes(sha256="same")
    src = [
        CloudItem("p", "Camera Roll/IMG_1.jpg", 10, hashes=h, repo="source"),
        CloudItem("s", "Camera Roll/IMG_1.jpg.json", 5, hashes=FileHashes(sha256="sidecar"), repo="source"),
    ]
    tgt = [CloudItem("t", "Google Photos/IMG_1.jpg", 10, hashes=h, repo="target")]
    plan = build_plan(src, tgt, source_fs="a", target_fs="b", source_type="onedrive", target_type="drive")
    a = by_source(plan)
    assert a["Camera Roll/IMG_1.jpg"].kind is ActionKind.SKIP
    side = a["Camera Roll/IMG_1.jpg.json"]
    assert side.kind is ActionKind.SKIP and side.dup_target_path is None
    assert not is_cleanup_eligible(side)


# --------------------------------------------------------------------------- transfer + verification


async def test_full_transfer_verify_and_verified_only_cleanup(sandbox):
    od, gd = sandbox
    s, t, plan = await make_plan(od, gd)
    store = SessionStore.create(plan)
    seen = []
    progress = await TransferEngine(store, s, t, concurrency=3, on_progress=seen.append).run()
    assert progress.finished and progress.failed == 0
    assert progress.verified == len(plan.copy_actions)
    assert progress.dup_verified == 1 and progress.manifest_written
    assert (gd / ".cloudhop" / "layout.json").exists()
    assert (gd / "Google Photos" / "2019" / "07" / "IMG_0042.jpg").exists()
    for a in store.get_actions(ActionStatus.VERIFIED):
        assert a.verified_algorithm == "sha256" and a.verified_hash
    assert seen

    # Cleanup in Trash mode: local files are moved into .cloudhop/trash, never lost.
    result = await execute_cleanup(store, s, ["Pictures"], use_trash=True)
    assert result.failed == [] and result.protected == []
    assert "Pictures/Camera Roll/2023/12/IMG_20231224_200000.jpg" in result.deleted  # verified exact dup
    assert not (od / "Pictures").exists() or not any((od / "Pictures").rglob("*.*"))
    assert any((od / ".cloudhop" / "trash").rglob("IMG_20231224_200000.jpg"))
    assert store.counts()["cleaned_up"] == len(result.deleted)
    # Reports
    plan_after = store.load_plan()
    assert "Duplicate Review" in render_duplicates_markdown(plan_after.clusters)
    assert "cleaned_up" in render_summary_markdown(plan_after)
    paths = save_reports(plan_after)
    assert all(p.exists() for p in paths.values())


class FlakyClient(LocalPythonClient):
    def __init__(self, fail_names: set[str]):
        super().__init__()
        self.fail_names = set(fail_names)

    async def copyfile(self, src_fs, src_remote, dst_fs, dst_remote):
        if any(src_remote.endswith(n) for n in self.fail_names):
            raise RcloneError("simulated 503 from cloud")
        await super().copyfile(src_fs, src_remote, dst_fs, dst_remote)


async def test_failures_are_protected_and_retry_failed_only_reruns_failures(sandbox):
    od, gd = sandbox
    client = FlakyClient({"kyoto_garden.jpg", "notes.txt"})
    s, t, plan = await make_plan(od, gd, client=client)
    store = SessionStore.create(plan)
    progress = await TransferEngine(store, s, t).run()
    assert progress.failed == 2
    failed = store.get_actions(ActionStatus.FAILED)
    assert {a.source_path for a in failed} == {"Pictures/Trips/Kyoto 2025/kyoto_garden.jpg", "notes.txt"}
    assert all("503" in (a.error or "") for a in failed)

    tree = {n.path: n for n in build_cleanup_tree(store.get_actions())}
    assert tree["Pictures"].protected == 1 and tree[""].protected == 1
    result = await execute_cleanup(store, s, ["Pictures", ""], use_trash=False)
    assert ("Pictures/Trips/Kyoto 2025/kyoto_garden.jpg", "transfer failed") in result.protected
    assert (od / "Pictures" / "Trips" / "Kyoto 2025" / "kyoto_garden.jpg").exists()
    assert (od / "notes.txt").exists()

    copies_before = client.copies
    client.fail_names.clear()
    # Plain resume does not touch failed files...
    await TransferEngine(store, s, t).run()
    assert client.copies == copies_before and store.counts()["failed"] == 2
    # ...retry_failed re-runs only the failures; verified files are never re-transferred.
    progress = await TransferEngine(store, s, t).run(retry_failed=True)
    assert progress.failed == 0
    assert client.copies == copies_before + 2


async def test_interrupted_session_resumes(sandbox):
    od, gd = sandbox
    s, t, plan = await make_plan(od, gd)
    store = SessionStore.create(plan)
    first = plan.copy_actions[0]
    store.mark_in_progress(first.action_id)  # simulate a crash mid-copy
    engine = TransferEngine(store, s, t, concurrency=1)

    async def cancel_after_first(p):
        if p.verified >= 3:
            engine.cancel()

    engine.on_progress = cancel_after_first
    progress = await engine.run()
    assert progress.cancelled and not progress.finished
    assert store.header()["state"] == "cancelled"
    remaining = store.counts()["pending"]
    assert remaining > 0
    progress = await TransferEngine(store, s, t).run()
    assert progress.finished and progress.failed == 0 and store.counts()["pending"] == 0
    assert any(x.plan_id == plan.plan_id for x in list_sessions())


async def test_pause_blocks_new_transfers(sandbox):
    od, gd = sandbox
    s, t, plan = await make_plan(od, gd)
    store = SessionStore.create(plan)
    engine = TransferEngine(store, s, t, concurrency=1)
    engine.pause()
    task = asyncio.create_task(engine.run())
    await asyncio.sleep(0.2)
    assert store.counts()["verified"] == 0
    engine.resume()
    progress = await asyncio.wait_for(task, 30)
    assert progress.finished


async def test_disjoint_hash_types_are_verified_by_streaming(tmp_path):
    src, dst = tmp_path / "od", tmp_path / "gd"
    (src / "Pictures" / "Camera Roll").mkdir(parents=True)
    (src / "Pictures" / "Camera Roll" / "IMG_20240101_000000.jpg").write_bytes(b"photo-bytes" * 50)
    dst.mkdir()
    # Emulate personal OneDrive (quickxor only) -> Google Drive (md5 only).
    client = LocalPythonClient({str(src): ("quickxor",), str(dst): ("md5",)})
    s = RcloneRepo(RepoSpec("source", str(src), "onedrive"), client)
    t = RcloneRepo(RepoSpec("target", str(dst), "drive"), client)
    items = await s.list_items()
    assert items[0].hashes.algorithms() == ["quickxor"]
    plan = build_plan(items, [], source_fs=s.fs, target_fs=t.fs, source_type="onedrive", target_type="drive")
    assert plan.copy_actions[0].target_path == "2024/01/IMG_20240101_000000.jpg"  # empty chosen folder
    store = SessionStore.create(plan)
    progress = await TransferEngine(store, s, t).run()
    assert progress.verified == 1
    verified = store.get_actions(ActionStatus.VERIFIED)[0]
    assert verified.verified_algorithm == "md5"  # destination-native hash computed from the source stream


async def test_verification_failures(tmp_path):
    src, dst = tmp_path / "s", tmp_path / "d"
    src.mkdir()
    dst.mkdir()
    (src / "a.txt").write_bytes(b"source")
    (dst / "a.txt").write_bytes(b"other!")
    client = LocalPythonClient()
    s = RcloneRepo(RepoSpec("source", str(src), "local"), client)
    t = RcloneRepo(RepoSpec("target", str(dst), "local"), client)
    item = (await s.list_items())[0]
    action = TransferAction("a1", item.item_id, "a.txt", "a.txt", item.size, source_hashes=item.hashes)
    with pytest.raises(Exception, match="mismatch"):
        await verify_copy(action, s, t)
    missing = TransferAction("a2", item.item_id, "a.txt", "nope.txt", item.size, source_hashes=item.hashes)
    with pytest.raises(Exception, match="missing"):
        await verify_copy(missing, s, t)


async def test_occupied_destination_is_never_overwritten(tmp_path):
    src, dst = tmp_path / "s", tmp_path / "d"
    (src / "Docs").mkdir(parents=True)
    dst.mkdir()
    (src / "Docs" / "report.pdf").write_bytes(b"mine")
    client = LocalPythonClient()
    s = RcloneRepo(RepoSpec("source", str(src), "local"), client)
    t = RcloneRepo(RepoSpec("target", str(dst), "local"), client)
    plan = build_plan(await s.list_items(), [], source_fs=s.fs, target_fs=t.fs, source_type="local",
                      target_type="local")
    target_path = plan.copy_actions[0].target_path
    occupied = dst.joinpath(*target_path.split("/"))
    occupied.parent.mkdir(parents=True)
    occupied.write_bytes(b"someone else's file")  # appeared after planning
    store = SessionStore.create(plan)
    progress = await TransferEngine(store, s, t).run()
    assert progress.failed == 1
    assert occupied.read_bytes() == b"someone else's file"
    assert "refusing to overwrite" in store.get_actions(ActionStatus.FAILED)[0].error


def test_workspace_exports_are_protected_from_cleanup():
    a = TransferAction("x", "id", "Docs/Budget.xlsx", "01_Documents/Budget.xlsx", -1, is_google_doc=True,
                       status=ActionStatus.VERIFIED, verified_algorithm=WORKSPACE_EXPORT_ALGO, verified_hash="size:9")
    assert not is_cleanup_eligible(a)
    b = TransferAction("y", "id2", "a.jpg", "b.jpg", 5, status=ActionStatus.VERIFIED, verified_algorithm="md5",
                       verified_hash="abc")
    assert is_cleanup_eligible(b)
    c = TransferAction("z", "id3", "a.jpg", "b.jpg", 5, status=ActionStatus.SKIPPED, dup_target_path="b.jpg",
                       dup_verified=False)
    assert not is_cleanup_eligible(c)


def test_granular_cleanup_tree():
    actions = [
        TransferAction("1", "1", "Pictures/Camera Roll/a.jpg", "x", 5, status=ActionStatus.VERIFIED,
                       verified_algorithm="md5", verified_hash="h"),
        TransferAction("2", "2", "Pictures/Trips/b.jpg", "y", 5, status=ActionStatus.FAILED),
        TransferAction("3", "3", "root.txt", "z", 5, status=ActionStatus.VERIFIED, verified_algorithm="md5",
                       verified_hash="h"),
    ]
    top = {n.path: n for n in build_cleanup_tree(actions)}
    assert set(top) == {"", "Pictures"} and top["Pictures"].deletable == 1 and top["Pictures"].protected == 1
    granular = {n.path: n for n in build_cleanup_tree(actions, granular=True)}
    assert granular["Pictures/Trips"].protected == 1 and granular["Pictures/Camera Roll"].deletable == 1


def test_session_files_are_closed_on_windows(tmp_path):
    src = [CloudItem("a", "a.txt", 3, hashes=FileHashes(md5="x"), repo="source")]
    plan = build_plan(src, [], source_fs="s", target_fs="t", source_type="local", target_type="local")
    store = SessionStore.create(plan, tmp_path)
    store.counts()
    store.mark_cluster_reviewed("none")
    assert list_sessions(tmp_path)[0].plan_id == plan.plan_id
    store.path.unlink()  # would raise PermissionError [WinError 32] if a handle leaked
    assert not store.path.exists()


async def test_missing_destination_folder_is_treated_as_empty(tmp_path):
    src = tmp_path / "src"
    (src / "Docs").mkdir(parents=True)
    (src / "Docs" / "a.pdf").write_bytes(b"pdf")
    client = LocalPythonClient()
    s = RcloneRepo(RepoSpec("source", str(src), "local"), client)
    t = RcloneRepo(RepoSpec("target", str(tmp_path / "does_not_exist_yet"), "local"), client)
    rt = await scan_repository(t)
    assert rt.error is None and rt.items == []
    # ...but a missing *source* is still an error.
    rs = await scan_repository(RcloneRepo(RepoSpec("source", str(tmp_path / "nope"), "local"), client))
    assert rs.error and "not found" in rs.error
    plan = build_plan((await scan_repository(s)).items, rt.items, source_fs=s.fs, target_fs=t.fs,
                      source_type="local", target_type="local")
    store = SessionStore.create(plan)
    progress = await TransferEngine(store, s, t).run()
    assert progress.verified == 1 and (tmp_path / "does_not_exist_yet").exists()


async def test_missing_source_suggests_existing_folders(tmp_path):
    (tmp_path / "사진").mkdir()
    (tmp_path / "문서").mkdir()
    repo = RcloneRepo(RepoSpec("source", str(tmp_path / "Pictures"), "local"), LocalPythonClient())
    result = await scan_repository(repo)
    assert "not found" in result.error and "사진" in result.error and "문서" in result.error


def test_empty_selected_destination_folder_receives_media_directly():
    from datetime import datetime, timezone
    src = [CloudItem("p", "Camera Roll/2026/20260721_063651.jpg", 10, hashes=FileHashes(quickxor="q"),
                     repo="source")]
    plan = build_plan(src, [], source_fs="onedrive:사진", target_fs="gdrive:Pictures",
                      source_type="onedrive", target_type="drive")
    assert plan.target_profile.detected_from == "selected folder"
    assert plan.copy_actions[0].target_path == "2026/07/20260721_063651.jpg"
    # Whole-drive destination keeps the provider convention.
    plan = build_plan(src, [], source_fs="onedrive:", target_fs="gdrive:", source_type="onedrive",
                      target_type="drive")
    assert plan.copy_actions[0].target_path == "Google Photos/2026/07/20260721_063651.jpg"


async def test_disjoint_hash_staged_copy_avoids_second_download(tmp_path):
    """OneDrive (quickxor) -> Drive (md5) hashes locally during transfer with zero hashsum downloads."""
    src, dst = tmp_path / "od", tmp_path / "gd"
    (src / "Pictures" / "Camera Roll").mkdir(parents=True)
    (src / "Pictures" / "Camera Roll" / "IMG_20240101_000000.jpg").write_bytes(b"photo-bytes" * 50)
    dst.mkdir()

    class CountingClient(LocalPythonClient):
        def __init__(self, hash_types_by_fs):
            super().__init__(hash_types_by_fs)
            self.hashsum_calls = 0
            self.stat_calls = 0

        async def hashsum(self, fs, remote, algorithm, *, download=True):
            self.hashsum_calls += 1
            return await super().hashsum(fs, remote, algorithm, download=download)

        async def stat(self, fs, remote, *, hashes=True):
            self.stat_calls += 1
            return await super().stat(fs, remote, hashes=hashes)

    client = CountingClient({str(src): ("quickxor",), str(dst): ("md5",)})
    s = RcloneRepo(RepoSpec("source", str(src), "onedrive"), client)
    t = RcloneRepo(RepoSpec("target", str(dst), "drive"), client)
    items = await s.list_items()
    plan = build_plan(items, [], source_fs=s.fs, target_fs=t.fs, source_type="onedrive", target_type="drive")
    store = SessionStore.create(plan)
    progress = await TransferEngine(store, s, t).run()
    assert progress.verified == 1 and progress.failed == 0
    assert client.hashsum_calls == 0  # no second download!
    assert client.stat_calls == 1  # only post-copy stat, no wasted pre-copy stat!
    verified = store.get_actions(ActionStatus.VERIFIED)[0]
    assert verified.verified_algorithm == "md5" and verified.verified_hash


def test_session_progress_stats_and_ensure_indexes(tmp_path):
    src = [
        CloudItem("a", "a.txt", 10, hashes=FileHashes(md5="x"), repo="source"),
        CloudItem("b", "b.txt", 20, hashes=FileHashes(md5="y"), repo="source"),
    ]
    plan = build_plan(src, [], source_fs="s", target_fs="t", source_type="local", target_type="local")
    store = SessionStore.create(plan, tmp_path)
    store.ensure_indexes()
    store.mark_verified(plan.copy_actions[0].action_id, "md5", "x")
    stats = store.progress_stats()
    assert stats["total_copies"] == 2
    assert stats["verified"] == 1
    assert stats["pending"] == 1
    assert stats["bytes_total"] == 30
    assert stats["bytes_done"] == 10
