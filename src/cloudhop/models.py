"""Core data models shared by the rclone layer, the planning engine and the TUI.

Plain dataclasses are used on purpose: zero compiled dependencies, which keeps
CloudHop installable on Windows ARM64 without any native wheels.
"""

from __future__ import annotations

import posixpath
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any

# Hash algorithms CloudHop understands, strongest first.
HASH_PRIORITY: tuple[str, ...] = ("sha256", "md5", "quickxor", "sha1")


class FileCategory(str, Enum):
    PHOTO = "photo"
    VIDEO = "video"
    SIDECAR = "sidecar"
    DOCUMENT = "document"
    SPREADSHEET = "spreadsheet"
    PRESENTATION = "presentation"
    CODE = "code"
    AUDIO = "audio"
    ARCHIVE = "archive"
    INSTALLER = "installer"
    PROJECT = "project"
    OTHER = "other"

    @property
    def is_media(self) -> bool:
        return self in (FileCategory.PHOTO, FileCategory.VIDEO)


class FolderRole(str, Enum):
    APP_MANAGED = "app_managed"
    CURATED_ALBUM = "curated_album"
    DISORGANIZED = "disorganized"


class MatchBasis(str, Enum):
    SHA256 = "sha256"
    MD5 = "md5"
    QUICKXOR = "quickxor"
    SHA1 = "sha1"
    SIZE_AND_NAME = "size_and_name"
    SIZE_AND_TIMESTAMP = "size_and_timestamp"

    @property
    def is_exact(self) -> bool:
        return self.value in HASH_PRIORITY


class DuplicateScope(str, Enum):
    CROSS_REPO = "cross_repo"
    SOURCE_INTERNAL = "source_internal"
    TARGET_INTERNAL = "target_internal"


class DuplicatePolicy(str, Enum):
    SKIP_EXACT_TARGET_DUPLICATES = "skip_exact"
    TRANSFER_ALL = "transfer_all"

    @property
    def label(self) -> str:
        if self is DuplicatePolicy.SKIP_EXACT_TARGET_DUPLICATES:
            return "Skip exact target duplicates & flag all clusters"
        return "Transfer all (collision-safe names) & flag all clusters"


class ActionKind(str, Enum):
    COPY = "copy"
    SKIP = "skip"


class ActionStatus(str, Enum):
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    VERIFIED = "verified"
    SKIPPED = "skipped"
    FAILED = "failed"
    CLEANED_UP = "cleaned_up"


# Verification algorithm recorded for exported Google Workspace documents.
# These have no byte-identical source, so cleanup always protects them.
WORKSPACE_EXPORT_ALGO = "workspace-export"


@dataclass
class FileHashes:
    sha256: str | None = None
    md5: str | None = None
    quickxor: str | None = None
    sha1: str | None = None

    @classmethod
    def from_mapping(cls, data: dict[str, Any] | None) -> "FileHashes":
        data = data or {}
        values: dict[str, str | None] = {}
        for algo in HASH_PRIORITY:
            raw = data.get(algo)
            values[algo] = str(raw).strip().lower() if raw else None
        return cls(**values)

    def as_dict(self) -> dict[str, str]:
        return {a: v for a in HASH_PRIORITY if (v := getattr(self, a))}

    def algorithms(self) -> list[str]:
        return [a for a in HASH_PRIORITY if getattr(self, a)]

    def common_algorithms(self, other: "FileHashes") -> list[str]:
        return [a for a in HASH_PRIORITY if getattr(self, a) and getattr(other, a)]

    def match(self, other: "FileHashes") -> MatchBasis | None:
        """Return the strongest shared algorithm if hashes are equal, else None.

        If the two share an algorithm and the values differ, they are definitely
        different files (returns None) even if a weaker algorithm would agree.
        """
        common = self.common_algorithms(other)
        if not common:
            return None
        algo = common[0]
        if getattr(self, algo) == getattr(other, algo):
            return MatchBasis(algo)
        return None

    def __bool__(self) -> bool:  # pragma: no cover - trivial
        return bool(self.algorithms())


@dataclass
class CloudItem:
    """A single file in a repository, as reported by ``rclone lsjson``."""

    item_id: str
    path: str  # posix path relative to the repository root
    size: int
    mime_type: str = ""
    mod_time: datetime | None = None
    hashes: FileHashes = field(default_factory=FileHashes)
    metadata: dict[str, Any] = field(default_factory=dict)
    repo: str = "source"  # "source" | "target"
    taken_at: datetime | None = None
    taken_at_source: str = ""  # exif | takeout | filename | folder | mtime

    @property
    def name(self) -> str:
        return posixpath.basename(self.path)

    @property
    def folder(self) -> str:
        return posixpath.dirname(self.path)

    @property
    def extension(self) -> str:
        return posixpath.splitext(self.name)[1].lower()

    @property
    def is_google_doc(self) -> bool:
        return self.mime_type.startswith("application/vnd.google-apps.") or self.size < 0


@dataclass
class FolderProfile:
    folder: str
    role: FolderRole
    media_count: int = 0
    media_bytes: int = 0
    app_root: str = ""  # for app_managed folders: e.g. "Pictures/Camera Roll"
    album_name: str = ""  # for curated albums
    date_pattern: str = ""  # detected pattern of the folder relative to app_root


@dataclass
class MediaStructureProfile:
    repo: str
    backend_type: str
    media_root: str
    date_pattern: str
    folders: list[FolderProfile] = field(default_factory=list)
    total_media: int = 0
    detected_from: str = "conventions"  # structure | manifest | conventions | override

    def role_counts(self) -> dict[str, int]:
        counts = {r.value: 0 for r in FolderRole}
        for f in self.folders:
            counts[f.role.value] += f.media_count
        return counts

    def folder(self, path: str) -> FolderProfile | None:
        for f in self.folders:
            if f.folder == path:
                return f
        return None


@dataclass
class ClusterMember:
    repo: str
    item_id: str
    path: str
    size: int
    folder_role: str = ""


@dataclass
class DuplicateCluster:
    cluster_id: str
    basis: MatchBasis
    scope: DuplicateScope
    members: list[ClusterMember]
    primary_index: int = 0
    reviewed: bool = False

    @property
    def size(self) -> int:
        return self.members[0].size if self.members else 0

    @property
    def extra_bytes(self) -> int:
        return self.size * max(0, len(self.members) - 1)

    @property
    def primary(self) -> ClusterMember:
        return self.members[self.primary_index]

    def to_dict(self) -> dict[str, Any]:
        return {
            "cluster_id": self.cluster_id,
            "basis": self.basis.value,
            "scope": self.scope.value,
            "primary_index": self.primary_index,
            "reviewed": self.reviewed,
            "extra_bytes": self.extra_bytes,
            "members": [asdict(m) for m in self.members],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "DuplicateCluster":
        return cls(
            cluster_id=data["cluster_id"],
            basis=MatchBasis(data["basis"]),
            scope=DuplicateScope(data["scope"]),
            members=[ClusterMember(**m) for m in data["members"]],
            primary_index=int(data.get("primary_index", 0)),
            reviewed=bool(data.get("reviewed", False)),
        )


@dataclass
class LayoutChange:
    before: str
    after: str
    reason: str


@dataclass
class UnifiedLayoutPlan:
    enabled: bool
    folders: dict[str, str]  # category value -> top-level folder
    project_roots: list[str] = field(default_factory=list)
    changes: list[LayoutChange] = field(default_factory=list)
    sanitized: list[LayoutChange] = field(default_factory=list)


@dataclass
class PlanOptions:
    unified_layout: bool = True
    organize_loose_media_by_date: bool = True
    duplicate_policy: DuplicatePolicy = DuplicatePolicy.SKIP_EXACT_TARGET_DUPLICATES
    target_media_root: str | None = None
    target_date_pattern: str | None = None

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["duplicate_policy"] = self.duplicate_policy.value
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PlanOptions":
        data = dict(data or {})
        if "duplicate_policy" in data:
            data["duplicate_policy"] = DuplicatePolicy(data["duplicate_policy"])
        return cls(**data)


@dataclass
class TransferAction:
    action_id: str
    source_item_id: str
    source_path: str
    target_path: str
    size: int
    kind: ActionKind = ActionKind.COPY
    status: ActionStatus = ActionStatus.PENDING
    category: str = FileCategory.OTHER.value
    folder_role: str = ""
    reason: str = ""
    parent_action_id: str | None = None
    cluster_id: str | None = None
    source_hashes: FileHashes = field(default_factory=FileHashes)
    is_google_doc: bool = False
    # Cross-repo exact duplicate already present on the destination.
    dup_target_path: str | None = None
    dup_basis: str | None = None
    dup_verified: bool = False
    verified_algorithm: str | None = None
    verified_hash: str | None = None
    error: str | None = None
    attempts: int = 0

    @property
    def source_folder(self) -> str:
        return posixpath.dirname(self.source_path)


@dataclass
class MigrationPlan:
    plan_id: str
    source_fs: str
    target_fs: str
    source_type: str
    target_type: str
    options: PlanOptions
    actions: list[TransferAction]
    clusters: list[DuplicateCluster]
    source_profile: MediaStructureProfile | None = None
    target_profile: MediaStructureProfile | None = None
    layout: UnifiedLayoutPlan | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    @property
    def copy_actions(self) -> list[TransferAction]:
        return [a for a in self.actions if a.kind is ActionKind.COPY]

    @property
    def skip_actions(self) -> list[TransferAction]:
        return [a for a in self.actions if a.kind is ActionKind.SKIP]

    @property
    def total_copy_bytes(self) -> int:
        return sum(max(0, a.size) for a in self.copy_actions)


@dataclass
class CleanupFolderNode:
    path: str  # "" means repository root (files directly in root)
    total: int = 0
    deletable: int = 0
    verified: int = 0
    dup_verified: int = 0
    protected: int = 0
    deletable_bytes: int = 0

    @property
    def label(self) -> str:
        return self.path or "(root files)"
