"""Markdown & JSON reports: plan summary, duplicate review, cleanup results."""

from __future__ import annotations

import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..config import reports_dir
from ..models import ActionStatus, DuplicateCluster, MigrationPlan


def human_bytes(n: float | int | None) -> str:
    if n is None:
        return "-"
    value = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(value) < 1024 or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


def _md_escape(text: str) -> str:
    return text.replace("|", "\\|")


def plan_stats(plan: MigrationPlan) -> dict[str, Any]:
    statuses = Counter(a.status.value for a in plan.actions)
    categories = Counter(a.category for a in plan.actions)
    roles = Counter(a.folder_role for a in plan.actions if a.folder_role)
    return {
        "actions": len(plan.actions),
        "copies": len(plan.copy_actions),
        "skips": len(plan.skip_actions),
        "copy_bytes": plan.total_copy_bytes,
        "statuses": dict(statuses),
        "categories": dict(categories),
        "folder_roles": dict(roles),
        "duplicate_clusters": len(plan.clusters),
        "duplicate_extra_bytes": sum(c.extra_bytes for c in plan.clusters),
        "project_roots": list(plan.layout.project_roots) if plan.layout else [],
        "renamed_for_compatibility": len(plan.layout.sanitized) if plan.layout else 0,
    }


def render_summary_markdown(plan: MigrationPlan) -> str:
    s = plan_stats(plan)
    tp = plan.target_profile
    lines = [
        f"# CloudHop Migration Summary — `{plan.plan_id}`",
        "",
        f"- **Source**: `{plan.source_fs}` ({plan.source_type})",
        f"- **Destination**: `{plan.target_fs}` ({plan.target_type})",
        f"- **Generated**: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}",
        f"- **Duplicate policy**: {plan.options.duplicate_policy.label}",
        f"- **Unified non-media layout**: {'on' if plan.options.unified_layout else 'off'}",
        f"- **Organize loose media by date**: {'on' if plan.options.organize_loose_media_by_date else 'off'}",
    ]
    if tp:
        lines.append(
            f"- **Target media root**: `{tp.media_root or '(selected folder)'}` / `{tp.date_pattern or '(flat)'}` (from {tp.detected_from})"
        )
    lines += [
        "",
        "## Totals",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Planned actions | {s['actions']} |",
        f"| Files to copy | {s['copies']} ({human_bytes(s['copy_bytes'])}) |",
        f"| Skipped exact duplicates | {s['skips']} |",
        f"| Duplicate clusters flagged | {s['duplicate_clusters']} ({human_bytes(s['duplicate_extra_bytes'])} extra) |",
        f"| Project folders kept intact | {len(s['project_roots'])} |",
        f"| Names fixed for cross-cloud compatibility | {s['renamed_for_compatibility']} |",
        "",
        "## Status",
        "",
        "| Status | Files |",
        "|---|---|",
    ]
    for status in ActionStatus:
        lines.append(f"| {status.value} | {s['statuses'].get(status.value, 0)} |")
    failed = [a for a in plan.actions if a.status is ActionStatus.FAILED]
    if failed:
        lines += ["", "## Failed files", "", "| Source | Error |", "|---|---|"]
        lines += [f"| `{_md_escape(a.source_path)}` | {_md_escape(a.error or '')} |" for a in failed]
    if plan.layout and plan.layout.project_roots:
        lines += ["", "## Project folders (moved intact)", ""]
        lines += [f"- `{p}`" for p in plan.layout.project_roots]
    lines += ["", "## Transfer manifest", "", "| Status | Source | Destination | Reason |", "|---|---|---|---|"]
    for a in plan.actions:
        lines.append(
            f"| {a.status.value} | `{_md_escape(a.source_path)}` | `{_md_escape(a.target_path)}` | {_md_escape(a.reason)} |"
        )
    return "\n".join(lines) + "\n"


def render_duplicates_markdown(clusters: list[DuplicateCluster], *, source_fs: str = "", target_fs: str = "") -> str:
    lines = [
        "# CloudHop Duplicate Review Report",
        "",
        f"- **Source**: `{source_fs or '-'}`",
        f"- **Destination**: `{target_fs or '-'}`",
        f"- **Clusters**: {len(clusters)} "
        f"({sum(1 for c in clusters if c.reviewed)} reviewed, {human_bytes(sum(c.extra_bytes for c in clusters))} extra)",
        "",
        "Duplicates are never deleted automatically. Every location is listed so you can decide what to keep.",
        "",
    ]
    for c in clusters:
        lines += [
            f"## {c.cluster_id} — {c.scope.value.replace('_', '-')} — {c.basis.value}"
            f"{' ✓ reviewed' if c.reviewed else ''}",
            "",
            f"Size {human_bytes(c.size)} × {len(c.members)} copies → {human_bytes(c.extra_bytes)} extra",
            "",
            "| | Cloud | Path | Folder role |",
            "|---|---|---|---|",
        ]
        for i, m in enumerate(c.members):
            mark = "primary" if i == c.primary_index else ""
            lines.append(f"| {mark} | {m.repo} | `{_md_escape(m.path)}` | {m.folder_role or '-'} |")
        lines.append("")
    return "\n".join(lines) + "\n"


def plan_to_json(plan: MigrationPlan) -> dict[str, Any]:
    return {
        "plan_id": plan.plan_id,
        "source": {"fs": plan.source_fs, "type": plan.source_type},
        "target": {"fs": plan.target_fs, "type": plan.target_type},
        "options": plan.options.to_dict(),
        "stats": plan_stats(plan),
        "target_structure": {
            "media_root": plan.target_profile.media_root if plan.target_profile else None,
            "date_pattern": plan.target_profile.date_pattern if plan.target_profile else None,
        },
        "actions": [
            {
                "action_id": a.action_id,
                "kind": a.kind.value,
                "status": a.status.value,
                "source_path": a.source_path,
                "target_path": a.target_path,
                "size": a.size,
                "category": a.category,
                "folder_role": a.folder_role,
                "reason": a.reason,
                "cluster_id": a.cluster_id,
                "verified_algorithm": a.verified_algorithm,
                "verified_hash": a.verified_hash,
                "dup_target_path": a.dup_target_path,
                "dup_verified": a.dup_verified,
                "error": a.error,
            }
            for a in plan.actions
        ],
        "duplicate_clusters": [c.to_dict() for c in plan.clusters],
    }


def save_reports(plan: MigrationPlan, directory: Path | None = None) -> dict[str, Path]:
    directory = directory or reports_dir()
    directory.mkdir(parents=True, exist_ok=True)
    paths = {
        "summary_md": directory / f"{plan.plan_id}_summary.md",
        "duplicates_md": directory / f"{plan.plan_id}_duplicates.md",
        "plan_json": directory / f"{plan.plan_id}_plan.json",
    }
    paths["summary_md"].write_text(render_summary_markdown(plan), encoding="utf-8")
    paths["duplicates_md"].write_text(
        render_duplicates_markdown(plan.clusters, source_fs=plan.source_fs, target_fs=plan.target_fs),
        encoding="utf-8",
    )
    paths["plan_json"].write_text(json.dumps(plan_to_json(plan), indent=2, ensure_ascii=False), encoding="utf-8")
    return paths


def save_duplicate_report(plan: MigrationPlan, directory: Path | None = None) -> Path:
    directory = directory or reports_dir()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{plan.plan_id}_duplicates.md"
    path.write_text(
        render_duplicates_markdown(plan.clusters, source_fs=plan.source_fs, target_fs=plan.target_fs),
        encoding="utf-8",
    )
    return path

