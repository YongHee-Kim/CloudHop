"""Duplicate detection (Union-Find) and the MigrationPlan builder."""

from __future__ import annotations

import hashlib
import posixpath
import uuid
from collections import defaultdict
from dataclasses import replace
from datetime import datetime, timezone

from ..config import OrganizationRules
from ..models import (
    HASH_PRIORITY,
    ActionKind,
    ActionStatus,
    CloudItem,
    ClusterMember,
    DuplicateCluster,
    DuplicatePolicy,
    DuplicateScope,
    FileCategory,
    LayoutChange,
    MatchBasis,
    MediaStructureProfile,
    MigrationPlan,
    PlanOptions,
    TransferAction,
    UnifiedLayoutPlan,
)
from ..rclone.conventions import conventions_for
from ..rclone.runner import is_remote_spec
from .media import (
    classify_folder,
    is_media_name,
    map_media_target,
    pair_sidecars,
    profile_media_structure,
    resolve_capture_date,
    sidecar_target_name,
)
from .organizer import (
    apply_manifest_rules,
    classify_file,
    detect_project_roots,
    disambiguate,
    project_root_for,
    sanitize_path,
    unified_target,
)

_STRONG_DATE_SOURCES = {"exif", "takeout", "filename"}


class _UnionFind:
    def __init__(self, n: int) -> None:
        self.parent = list(range(n))
        self.basis: dict[int, MatchBasis] = {}

    def find(self, x: int) -> int:
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: int, b: int, basis: MatchBasis) -> None:
        ra, rb = self.find(a), self.find(b)
        combined = _combine(_combine(self.basis.get(ra), self.basis.get(rb)), basis)
        if ra != rb:
            self.parent[rb] = ra
            self.basis.pop(rb, None)
        self.basis[ra] = combined  # type: ignore[assignment]


def _combine(a: MatchBasis | None, b: MatchBasis | None) -> MatchBasis | None:
    """A cluster is only as strong as its weakest edge."""
    if a is None:
        return b
    if b is None:
        return a
    if not a.is_exact:
        return a
    if not b.is_exact:
        return b
    return a if HASH_PRIORITY.index(a.value) <= HASH_PRIORITY.index(b.value) else b


def _role(item: CloudItem) -> str:
    return classify_folder(item.folder).role.value if is_media_name(item.name) else ""


def find_duplicates(source_items: list[CloudItem], target_items: list[CloudItem]) -> list[DuplicateCluster]:
    items = [i for i in (*source_items, *target_items) if i.size > 0 and not i.is_google_doc]
    uf = _UnionFind(len(items))

    # 1) exact hash matches
    for algo in HASH_PRIORITY:
        groups: dict[str, list[int]] = defaultdict(list)
        for idx, item in enumerate(items):
            value = getattr(item.hashes, algo)
            if value:
                groups[value].append(idx)
        for members in groups.values():
            for other in members[1:]:
                if items[members[0]].hashes.match(items[other].hashes):
                    uf.union(members[0], other, MatchBasis(algo))

    # 2) likely matches for media whose hashes are not comparable (disjoint algorithms)
    def fallback(key_fn, basis: MatchBasis) -> None:
        groups: dict[tuple, list[int]] = defaultdict(list)
        for idx, item in enumerate(items):
            if is_media_name(item.name):
                key = key_fn(item)
                if key is not None:
                    groups[key].append(idx)
        for members in groups.values():
            for i, a in enumerate(members):
                for b in members[i + 1:]:
                    if not items[a].hashes.common_algorithms(items[b].hashes):
                        uf.union(a, b, basis)

    fallback(lambda i: (i.size, i.name.lower()), MatchBasis.SIZE_AND_NAME)
    fallback(
        lambda i: (i.size, i.taken_at.isoformat()) if i.taken_at and i.taken_at_source in _STRONG_DATE_SOURCES else None,
        MatchBasis.SIZE_AND_TIMESTAMP,
    )

    by_root: dict[int, list[int]] = defaultdict(list)
    for idx in range(len(items)):
        by_root[uf.find(idx)].append(idx)

    clusters: list[DuplicateCluster] = []
    for root, members in by_root.items():
        if len(members) < 2:
            continue
        member_items = sorted((items[m] for m in members), key=lambda i: (i.repo != "target", i.path))
        repos = {i.repo for i in member_items}
        if repos == {"source", "target"}:
            scope = DuplicateScope.CROSS_REPO
        elif repos == {"source"}:
            scope = DuplicateScope.SOURCE_INTERNAL
        else:
            scope = DuplicateScope.TARGET_INTERNAL
        cms = [ClusterMember(i.repo, i.item_id, i.path, i.size, _role(i)) for i in member_items]
        primary = 0
        if scope is DuplicateScope.SOURCE_INTERNAL:
            ranked = sorted(range(len(cms)), key=lambda k: (cms[k].folder_role != "app_managed", len(cms[k].path)))
            primary = ranked[0]
        key = "|".join(sorted(f"{m.repo}:{m.item_id}" for m in cms))
        clusters.append(
            DuplicateCluster(
                cluster_id="dup-" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:10],
                basis=uf.basis.get(root) or MatchBasis.SIZE_AND_NAME,
                scope=scope,
                members=cms,
                primary_index=primary,
            )
        )
    clusters.sort(key=lambda c: (-c.extra_bytes, c.cluster_id))
    return clusters


def _exact_target_index(target_items: list[CloudItem]) -> dict[tuple[str, str], CloudItem]:
    index: dict[tuple[str, str], CloudItem] = {}
    for item in sorted(target_items, key=lambda i: i.path):
        if item.size <= 0:
            continue
        for algo, value in item.hashes.as_dict().items():
            index.setdefault((algo, value), item)
    return index


def _exact_target_match(item: CloudItem, index: dict[tuple[str, str], CloudItem]) -> tuple[CloudItem, MatchBasis] | None:
    if item.size <= 0 or item.is_google_doc:
        return None
    for algo, value in item.hashes.as_dict().items():
        candidate = index.get((algo, value))
        if candidate is not None and candidate.size == item.size:
            basis = item.hashes.match(candidate.hashes)
            if basis is not None:
                return candidate, basis
    return None


def _is_selected_subfolder(fs: str) -> bool:
    if not fs:
        return False
    if is_remote_spec(fs):
        return bool(fs.partition(":")[2].strip("/"))
    return True  # a local folder is always a folder the user chose


def resolve_target_structure(
    target_profile: MediaStructureProfile,
    options: PlanOptions,
    manifest: dict | None,
    target_fs: str = "",
) -> MediaStructureProfile:
    profile = replace(target_profile)
    if profile.detected_from == "conventions" and _is_selected_subfolder(target_fs):
        # The user picked a specific (media-less) destination folder: put media straight into it
        # (gdrive:Pictures/2026/07/...) instead of gdrive:Pictures/Google Photos/2026/07/...
        profile.media_root = ""
        profile.detected_from = "selected folder"
    if manifest and manifest.get("media_root"):
        profile.media_root = manifest["media_root"]
        profile.date_pattern = manifest.get("date_pattern") or profile.date_pattern
        profile.detected_from = "manifest"
    if options.target_media_root:
        profile.media_root = options.target_media_root.strip("/")
        profile.detected_from = "override"
    if options.target_date_pattern is not None and options.target_date_pattern != "":
        profile.date_pattern = options.target_date_pattern.strip("/")
        profile.detected_from = "override"
    return profile


def build_plan(
    source_items: list[CloudItem],
    target_items: list[CloudItem],
    *,
    source_fs: str,
    target_fs: str,
    source_type: str,
    target_type: str,
    options: PlanOptions | None = None,
    rules: OrganizationRules | None = None,
    target_manifest: dict | None = None,
    plan_id: str | None = None,
) -> MigrationPlan:
    options = options or PlanOptions()
    for item in (*source_items, *target_items):
        if item.taken_at is None:  # scanners normally resolve this (incl. Takeout JSON)
            resolve_capture_date(item)
    rules = apply_manifest_rules(rules or OrganizationRules(), target_manifest)
    source_profile = profile_media_structure(source_items, "source", source_type)
    target_profile = resolve_target_structure(
        profile_media_structure(target_items, "target", target_type), options, target_manifest, target_fs
    )
    clusters = find_duplicates(source_items, target_items)
    cluster_of: dict[tuple[str, str], str] = {}
    for c in clusters:
        for m in c.members:
            cluster_of[(m.repo, m.item_id)] = c.cluster_id

    target_index = _exact_target_index(target_items)
    case_insensitive = True  # safest for every hop (OneDrive/Windows are case-insensitive)
    used: set[str] = {(t.path.lower() if case_insensitive else t.path) for t in target_items}
    project_roots = detect_project_roots(source_items)
    sidecar_parent = pair_sidecars(source_items)
    by_id = {i.item_id: i for i in source_items}

    layout = UnifiedLayoutPlan(enabled=options.unified_layout, folders=dict(rules.folders), project_roots=project_roots)
    actions: list[TransferAction] = []
    action_for_item: dict[str, TransferAction] = {}
    max_path = min(240, conventions_for(target_type).max_path)

    def new_action(item: CloudItem, category: FileCategory, role: str, raw_target: str, reason: str) -> TransferAction:
        action = TransferAction(
            action_id=f"a{len(actions) + 1:06d}",
            source_item_id=item.item_id,
            source_path=item.path,
            target_path=raw_target,
            size=item.size,
            category=category.value,
            folder_role=role,
            reason=reason,
            cluster_id=cluster_of.get(("source", item.item_id)),
            source_hashes=item.hashes,
            is_google_doc=item.is_google_doc,
        )
        actions.append(action)
        action_for_item[item.item_id] = action
        return action

    def finalize_copy(action: TransferAction, raw_target: str) -> None:
        safe, reasons = sanitize_path(raw_target, max_path)
        if reasons:
            layout.sanitized.append(LayoutChange(raw_target, safe, "; ".join(reasons)))
        action.target_path = disambiguate(safe, used, case_insensitive)
        if action.target_path != safe:
            action.reason += "; renamed to avoid a name collision"

    def try_skip(action: TransferAction, item: CloudItem) -> bool:
        match = _exact_target_match(item, target_index)
        if match is None:
            return False
        target, basis = match
        action.dup_target_path = target.path
        action.dup_basis = basis.value
        if options.duplicate_policy is DuplicatePolicy.SKIP_EXACT_TARGET_DUPLICATES:
            action.kind = ActionKind.SKIP
            action.status = ActionStatus.SKIPPED
            action.target_path = target.path
            action.reason = f"exact duplicate ({basis.value}) already at target: {target.path}"
            return True
        action.reason += f"; duplicate of target {target.path} (transferred per policy)"
        return False

    # Pass 1: everything except paired sidecars. App-managed originals go first so
    # they keep their names; loose copies get the " (2)" suffix on collisions.
    role_rank = {"app_managed": 0, "curated_album": 1}

    def order(i: CloudItem) -> tuple[int, str]:
        rank = role_rank.get(classify_folder(i.folder).role.value, 2) if is_media_name(i.name) else 3
        return rank, i.path

    for item in sorted(source_items, key=order):
        if item.item_id in sidecar_parent:
            continue
        category = classify_file(item)
        project = project_root_for(item.path, project_roots)
        if project is not None and options.unified_layout:
            raw, reason = unified_target(item, category, rules, project_roots)
            role = "project"
        elif project is not None:
            raw, reason, role = item.path, "project folder kept intact", "project"
        elif category in (FileCategory.PHOTO, FileCategory.VIDEO, FileCategory.SIDECAR):
            folder_cls = classify_folder(item.folder)
            raw, reason = map_media_target(
                item, folder_cls, target_profile.media_root, target_profile.date_pattern,
                options.organize_loose_media_by_date,
            )
            role = folder_cls.role.value
        elif options.unified_layout:
            raw, reason = unified_target(item, category, rules, project_roots)
            role = ""
            if raw != item.path:
                layout.changes.append(LayoutChange(item.path, raw, reason))
        else:
            raw, reason, role = item.path, "original path kept", ""
        action = new_action(item, category, role, raw, reason)
        if not try_skip(action, item):
            finalize_copy(action, raw)

    # Pass 2: sidecars follow their parent into the exact same folder.
    for item in sorted(source_items, key=lambda i: i.path):
        parent_id = sidecar_parent.get(item.item_id)
        if parent_id is None:
            continue
        parent_action = action_for_item[parent_id]
        parent_item = by_id[parent_id]
        action = new_action(item, FileCategory.SIDECAR, parent_action.folder_role, "", "")
        action.parent_action_id = parent_action.action_id
        if parent_action.kind is ActionKind.SKIP:
            if not try_skip(action, item):
                # Not copied, therefore never verified: cleanup will protect it.
                action.kind = ActionKind.SKIP
                action.status = ActionStatus.SKIPPED
                action.target_path = posixpath.join(posixpath.dirname(parent_action.target_path), item.name)
                action.reason = "sidecar of a skipped exact duplicate (not copied; protected from cleanup)"
            continue
        new_name = sidecar_target_name(
            item.name, parent_item.name, posixpath.basename(parent_action.target_path)
        )
        raw = posixpath.join(posixpath.dirname(parent_action.target_path), new_name)
        action.reason = f"sidecar follows {parent_item.name}"
        if not try_skip(action, item):
            finalize_copy(action, raw)

    return MigrationPlan(
        plan_id=plan_id or datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6],
        source_fs=source_fs,
        target_fs=target_fs,
        source_type=source_type,
        target_type=target_type,
        options=options,
        actions=actions,
        clusters=clusters,
        source_profile=source_profile,
        target_profile=target_profile,
        layout=layout,
    )
