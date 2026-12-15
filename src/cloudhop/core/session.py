"""Resumable SQLite session store (``~/.cloudhop/sessions/<plan_id>.db``).

Every connection is opened through ``_connect()`` which serializes access with a
lock, uses a generous busy timeout and *always closes* the handle (a bare
``with sqlite3.connect()`` only commits; on Windows the leaked handle causes
``PermissionError: [WinError 32]`` later).
"""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from ..config import sessions_dir
from ..models import (
    ActionKind,
    ActionStatus,
    DuplicateCluster,
    FileHashes,
    MediaStructureProfile,
    MigrationPlan,
    PlanOptions,
    TransferAction,
    UnifiedLayoutPlan,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS header (
    plan_id TEXT PRIMARY KEY,
    source_fs TEXT NOT NULL,
    target_fs TEXT NOT NULL,
    source_type TEXT NOT NULL,
    target_type TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    options_json TEXT NOT NULL,
    extra_json TEXT NOT NULL,
    total_actions INTEGER NOT NULL,
    total_bytes INTEGER NOT NULL,
    state TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS actions (
    action_id TEXT PRIMARY KEY,
    seq INTEGER NOT NULL,
    source_item_id TEXT NOT NULL,
    source_path TEXT NOT NULL,
    target_path TEXT NOT NULL,
    size INTEGER NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    category TEXT NOT NULL,
    folder_role TEXT NOT NULL,
    reason TEXT NOT NULL,
    parent_action_id TEXT,
    cluster_id TEXT,
    source_hashes TEXT NOT NULL,
    is_google_doc INTEGER NOT NULL,
    dup_target_path TEXT,
    dup_basis TEXT,
    dup_verified INTEGER NOT NULL DEFAULT 0,
    verified_algorithm TEXT,
    verified_hash TEXT,
    error TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_actions_status ON actions(status);
CREATE INDEX IF NOT EXISTS idx_actions_kind_status_seq ON actions(kind, status, seq);
CREATE TABLE IF NOT EXISTS clusters (
    cluster_id TEXT PRIMARY KEY,
    data_json TEXT NOT NULL,
    reviewed INTEGER NOT NULL DEFAULT 0
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class SessionSummary:
    plan_id: str
    path: Path
    source_fs: str
    target_fs: str
    created_at: str
    updated_at: str
    state: str
    total_actions: int
    total_bytes: int
    counts: dict[str, int]

    @property
    def remaining(self) -> int:
        return self.counts.get("pending", 0) + self.counts.get("in_progress", 0) + self.counts.get("failed", 0)


def _profile_to_dict(p: MediaStructureProfile | None) -> dict[str, Any] | None:
    if p is None:
        return None
    return {
        "repo": p.repo,
        "backend_type": p.backend_type,
        "media_root": p.media_root,
        "date_pattern": p.date_pattern,
        "total_media": p.total_media,
        "detected_from": p.detected_from,
    }


def _profile_from_dict(d: dict[str, Any] | None) -> MediaStructureProfile | None:
    if not d:
        return None
    return MediaStructureProfile(**d)


class SessionStore:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()

    # ------------------------------------------------------------ connection

    @contextmanager
    def _connect(self, *, readonly: bool = False) -> Iterator[sqlite3.Connection]:
        with self._lock:
            if readonly:
                conn = sqlite3.connect(f"{self.path.as_uri()}?mode=ro", uri=True, timeout=30.0)
            else:
                conn = sqlite3.connect(self.path, timeout=30.0)
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.execute("PRAGMA temp_store=MEMORY")
            conn.row_factory = sqlite3.Row
            try:
                yield conn
                if not readonly:
                    conn.commit()
            except Exception:
                if not readonly:
                    conn.rollback()
                raise
            finally:
                conn.close()

    # ------------------------------------------------------------ creation / loading

    @classmethod
    def for_plan_id(cls, plan_id: str, directory: Path | None = None) -> "SessionStore":
        return cls((directory or sessions_dir()) / f"{plan_id}.db")

    @classmethod
    def create(cls, plan: MigrationPlan, directory: Path | None = None) -> "SessionStore":
        store = cls.for_plan_id(plan.plan_id, directory)
        store.path.parent.mkdir(parents=True, exist_ok=True)
        if store.path.exists():
            raise FileExistsError(f"session already exists: {store.path}")
        extra = {
            "source_profile": _profile_to_dict(plan.source_profile),
            "target_profile": _profile_to_dict(plan.target_profile),
            "layout": {
                "enabled": plan.layout.enabled,
                "folders": plan.layout.folders,
                "project_roots": plan.layout.project_roots,
            }
            if plan.layout
            else None,
        }
        with store._connect() as conn:
            conn.executescript(SCHEMA)
            now = _now()
            conn.execute(
                "INSERT INTO header VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    plan.plan_id, plan.source_fs, plan.target_fs, plan.source_type, plan.target_type,
                    plan.created_at.isoformat(), now, json.dumps(plan.options.to_dict()), json.dumps(extra),
                    len(plan.actions), plan.total_copy_bytes, "planned",
                ),
            )
            conn.executemany(
                "INSERT INTO actions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [
                    (
                        a.action_id, seq, a.source_item_id, a.source_path, a.target_path, a.size, a.kind.value,
                        a.status.value, a.category, a.folder_role, a.reason, a.parent_action_id, a.cluster_id,
                        json.dumps(a.source_hashes.as_dict()), int(a.is_google_doc), a.dup_target_path,
                        a.dup_basis, int(a.dup_verified), a.verified_algorithm, a.verified_hash, a.error,
                        a.attempts, now,
                    )
                    for seq, a in enumerate(plan.actions)
                ],
            )
            conn.executemany(
                "INSERT INTO clusters VALUES (?,?,?)",
                [(c.cluster_id, json.dumps(c.to_dict()), int(c.reviewed)) for c in plan.clusters],
            )
        return store

    def header(self) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM header").fetchone()
        if row is None:
            raise ValueError(f"empty session: {self.path}")
        data = dict(row)
        data["options"] = PlanOptions.from_dict(json.loads(data.pop("options_json")))
        data["extra"] = json.loads(data.pop("extra_json"))
        return data

    @property
    def plan_id(self) -> str:
        return self.path.stem

    def load_plan(self) -> MigrationPlan:
        h = self.header()
        extra = h["extra"]
        layout = None
        if extra.get("layout"):
            layout = UnifiedLayoutPlan(**extra["layout"])
        return MigrationPlan(
            plan_id=h["plan_id"],
            source_fs=h["source_fs"],
            target_fs=h["target_fs"],
            source_type=h["source_type"],
            target_type=h["target_type"],
            options=h["options"],
            actions=self.get_actions(),
            clusters=self.get_clusters(),
            source_profile=_profile_from_dict(extra.get("source_profile")),
            target_profile=_profile_from_dict(extra.get("target_profile")),
            layout=layout,
            created_at=datetime.fromisoformat(h["created_at"]),
        )

    # ------------------------------------------------------------ actions

    @staticmethod
    def _row_to_action(row: sqlite3.Row) -> TransferAction:
        return TransferAction(
            action_id=row["action_id"],
            source_item_id=row["source_item_id"],
            source_path=row["source_path"],
            target_path=row["target_path"],
            size=row["size"],
            kind=ActionKind(row["kind"]),
            status=ActionStatus(row["status"]),
            category=row["category"],
            folder_role=row["folder_role"],
            reason=row["reason"],
            parent_action_id=row["parent_action_id"],
            cluster_id=row["cluster_id"],
            source_hashes=FileHashes.from_mapping(json.loads(row["source_hashes"])),
            is_google_doc=bool(row["is_google_doc"]),
            dup_target_path=row["dup_target_path"],
            dup_basis=row["dup_basis"],
            dup_verified=bool(row["dup_verified"]),
            verified_algorithm=row["verified_algorithm"],
            verified_hash=row["verified_hash"],
            error=row["error"],
            attempts=row["attempts"],
        )

    def get_actions(self, *statuses: ActionStatus, kind: ActionKind | None = None) -> list[TransferAction]:
        sql = "SELECT * FROM actions"
        clauses, params = [], []
        if statuses:
            clauses.append(f"status IN ({','.join('?' * len(statuses))})")
            params += [s.value for s in statuses]
        if kind is not None:
            clauses.append("kind = ?")
            params.append(kind.value)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY seq"
        with self._connect() as conn:
            return [self._row_to_action(r) for r in conn.execute(sql, params).fetchall()]

    def get_action(self, action_id: str) -> TransferAction | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM actions WHERE action_id = ?", (action_id,)).fetchone()
        return self._row_to_action(row) if row else None

    def mark_in_progress(self, action_id: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE actions SET status=?, attempts=attempts+1, error=NULL, updated_at=? WHERE action_id=?",
                (ActionStatus.IN_PROGRESS.value, _now(), action_id),
            )

    def mark_verified(self, action_id: str, algorithm: str, value: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE actions SET status=?, verified_algorithm=?, verified_hash=?, error=NULL, updated_at=? "
                "WHERE action_id=?",
                (ActionStatus.VERIFIED.value, algorithm, value, _now(), action_id),
            )

    def mark_failed(self, action_id: str, error: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE actions SET status=?, error=?, updated_at=? WHERE action_id=?",
                (ActionStatus.FAILED.value, error[:2000], _now(), action_id),
            )

    def mark_dup_verified(self, action_id: str, verified: bool, algorithm: str | None, value: str | None,
                          error: str | None = None) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE actions SET dup_verified=?, verified_algorithm=?, verified_hash=?, error=?, updated_at=? "
                "WHERE action_id=?",
                (int(verified), algorithm, value, error, _now(), action_id),
            )

    def mark_cleaned_up(self, action_id: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE actions SET status=?, updated_at=? WHERE action_id=?",
                (ActionStatus.CLEANED_UP.value, _now(), action_id),
            )

    def reset_in_progress(self) -> int:
        """Interrupted copies are retried from scratch on resume."""
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE actions SET status=?, updated_at=? WHERE status=?",
                (ActionStatus.PENDING.value, _now(), ActionStatus.IN_PROGRESS.value),
            )
            return cur.rowcount

    def reset_failed_actions(self) -> int:
        """Only failed copies return to pending; verified ones are never re-transferred."""
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE actions SET status=?, error=NULL, updated_at=? WHERE status=? AND kind=?",
                (ActionStatus.PENDING.value, _now(), ActionStatus.FAILED.value, ActionKind.COPY.value),
            )
            return cur.rowcount

    def set_state(self, state: str) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE header SET state=?, updated_at=?", (state, _now()))

    def ensure_indexes(self) -> None:
        """Create performance indexes on older session DBs (safe, backward-compatible)."""
        with self._connect() as conn:
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_actions_kind_status_seq ON actions(kind, status, seq)"
            )

    def progress_stats(self) -> dict[str, int]:
        """Single-query aggregate counts and byte totals for TransferProgress."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT
                    SUM(CASE WHEN kind = 'copy' THEN 1 ELSE 0 END) AS total_copies,
                    SUM(CASE WHEN kind = 'copy' AND status IN ('verified', 'cleaned_up') THEN 1 ELSE 0 END) AS verified,
                    SUM(CASE WHEN kind = 'copy' AND status = 'failed' THEN 1 ELSE 0 END) AS failed,
                    SUM(CASE WHEN kind = 'copy' AND status IN ('pending', 'in_progress') THEN 1 ELSE 0 END) AS pending,
                    SUM(CASE WHEN status = 'skipped' THEN 1 ELSE 0 END) AS skipped,
                    SUM(CASE WHEN kind = 'skip' AND dup_verified != 0 THEN 1 ELSE 0 END) AS dup_verified,
                    SUM(CASE WHEN kind = 'copy' AND size > 0 THEN size ELSE 0 END) AS bytes_total,
                    SUM(CASE WHEN kind = 'copy' AND status IN ('verified', 'cleaned_up') AND size > 0 THEN size ELSE 0 END) AS bytes_done
                FROM actions
                """
            ).fetchone()
        if row is None:
            return {
                "total_copies": 0, "verified": 0, "failed": 0, "pending": 0,
                "skipped": 0, "dup_verified": 0, "bytes_total": 0, "bytes_done": 0,
            }
        return {k: int(row[k] or 0) for k in row.keys()}

    def counts(self) -> dict[str, int]:
        with self._connect() as conn:
            rows = conn.execute("SELECT status, COUNT(*) AS n FROM actions GROUP BY status").fetchall()
        counts = {s.value: 0 for s in ActionStatus}
        counts.update({r["status"]: r["n"] for r in rows})
        return counts

    # ------------------------------------------------------------ clusters

    def get_clusters(self) -> list[DuplicateCluster]:
        with self._connect() as conn:
            rows = conn.execute("SELECT data_json, reviewed FROM clusters").fetchall()
        clusters = []
        for row in rows:
            c = DuplicateCluster.from_dict(json.loads(row["data_json"]))
            c.reviewed = bool(row["reviewed"])
            clusters.append(c)
        clusters.sort(key=lambda c: (-c.extra_bytes, c.cluster_id))
        return clusters

    def mark_cluster_reviewed(self, cluster_id: str, reviewed: bool = True) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE clusters SET reviewed=? WHERE cluster_id=?", (int(reviewed), cluster_id))


def _summary_for(path: Path) -> SessionSummary | None:
    store = SessionStore(path)
    try:
        with store._connect(readonly=True) as conn:
            h = conn.execute("SELECT * FROM header").fetchone()
            rows = conn.execute("SELECT status, COUNT(*) AS n FROM actions GROUP BY status").fetchall()
    except sqlite3.Error:
        return None
    if h is None:
        return None
    counts = {s.value: 0 for s in ActionStatus}
    counts.update({r["status"]: r["n"] for r in rows})
    return SessionSummary(
        plan_id=h["plan_id"], path=path, source_fs=h["source_fs"], target_fs=h["target_fs"],
        created_at=h["created_at"], updated_at=h["updated_at"], state=h["state"],
        total_actions=h["total_actions"], total_bytes=h["total_bytes"], counts=counts,
    )


def list_sessions(directory: Path | None = None) -> list[SessionSummary]:
    """Read-only listing of every saved session, most recently updated first."""
    directory = directory or sessions_dir()
    if not directory.exists():
        return []
    summaries = [s for p in directory.glob("*.db") if (s := _summary_for(p)) is not None]
    summaries.sort(key=lambda s: s.updated_at, reverse=True)
    return summaries
