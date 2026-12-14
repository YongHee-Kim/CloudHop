"""Step 3 — Plan & Organize: live options and a four-tab preview of the plan."""

from __future__ import annotations

import asyncio
from collections import Counter

from textual import work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.screen import Screen
from textual.widgets import (
    Button,
    DataTable,
    Footer,
    Header,
    Input,
    Label,
    Select,
    Static,
    Switch,
    TabbedContent,
    TabPane,
    Tree,
)

from ...core.reports import human_bytes
from ...models import ActionKind, DuplicatePolicy, MigrationPlan
from ..widgets import StepBar

MAX_ROWS = 3000


def _add_path(tree_root, path: str, nodes: dict, label_suffix: str = "") -> None:
    parts = [p for p in path.split("/") if p]
    node, key = tree_root, ""
    for part in parts:
        key = f"{key}/{part}"
        if key not in nodes:
            nodes[key] = node.add(part, expand=key.count("/") <= 2)
        node = nodes[key]
    if label_suffix:
        node.set_label(f"{parts[-1] if parts else '/'}  [dim]{label_suffix}[/]")


class PlanScreen(Screen):
    BINDINGS = [("escape", "back", "Back"), ("t", "start", "Start Transfer"), ("/", "focus_filter", "Filter")]

    def compose(self) -> ComposeResult:
        yield Header()
        yield StepBar(3)
        with Horizontal(id="plan-controls"):
            yield Label("Unified layout")
            yield Switch(value=True, id="opt-unified")
            yield Label("Loose media by date")
            yield Switch(value=True, id="opt-bydate")
            yield Select([(p.label, p.value) for p in DuplicatePolicy], id="opt-policy", allow_blank=False,
                         value=DuplicatePolicy.SKIP_EXACT_TARGET_DUPLICATES.value)
        with Horizontal(id="plan-controls-2", classes="row"):
            yield Input(placeholder="Target media root", id="opt-root")
            yield Input(placeholder="Date pattern {YYYY}/{MM}", id="opt-pattern")
            yield Input(placeholder="Filter (path contains…)", id="filter")
        yield Static("", id="plan-status")
        with TabbedContent(id="plan-tabs"):
            with TabPane("Media & Structure", id="tab-media"):
                with Horizontal():
                    with Vertical(classes="tree-pane"):
                        yield Tree("Source media folders", id="tree-source")
                    with Vertical(classes="tree-pane"):
                        yield Tree("Destination after hop", id="tree-target")
                yield DataTable(id="roles-table", zebra_stripes=True)
            with TabPane("Duplicate Locations", id="tab-dups"):
                yield DataTable(id="dups-table", zebra_stripes=True, cursor_type="row")
            with TabPane("Unified Non-Media Layout", id="tab-layout"):
                yield Static("", id="layout-summary")
                yield DataTable(id="layout-table", zebra_stripes=True)
            with TabPane("Transfer Manifest", id="tab-manifest"):
                yield DataTable(id="manifest-table", zebra_stripes=True, cursor_type="row")
        with Horizontal(classes="buttons"):
            yield Button("← Back", id="btn-back")
            yield Button("Start Transfer & Verify →", id="btn-start", variant="primary")
        yield Footer()

    def on_mount(self) -> None:
        self._edited: set[str] = set()
        opts = self.app.state.options
        self.query_one("#opt-unified", Switch).value = opts.unified_layout
        self.query_one("#opt-bydate", Switch).value = opts.organize_loose_media_by_date
        self.query_one("#opt-policy", Select).value = opts.duplicate_policy.value
        plan = self.app.state.plan
        if plan and plan.target_profile:
            self.query_one("#opt-root", Input).value = opts.target_media_root or plan.target_profile.media_root
            self.query_one("#opt-pattern", Input).value = opts.target_date_pattern or plan.target_profile.date_pattern
        self.query_one("#roles-table", DataTable).add_columns("Repo", "Folder", "Role", "Media", "Album / app root")
        self.query_one("#dups-table", DataTable).add_columns(
            "Cluster", "Scope", "Match", "Copies", "Extra", "Primary", "Other locations"
        )
        self.query_one("#layout-table", DataTable).add_columns("Before", "After", "Why")
        self.query_one("#manifest-table", DataTable).add_columns("Action", "Source", "Destination", "Size", "Reason")
        self.render_plan()

    # ------------------------------------------------------------------ options

    def _collect_options(self) -> bool:
        opts = self.app.state.options
        before = opts.to_dict()
        opts.unified_layout = self.query_one("#opt-unified", Switch).value
        opts.organize_loose_media_by_date = self.query_one("#opt-bydate", Switch).value
        opts.duplicate_policy = DuplicatePolicy(self.query_one("#opt-policy", Select).selection)
        # Root/pattern become overrides only once the user has edited them (Enter).
        if "opt-root" in self._edited:
            opts.target_media_root = self.query_one("#opt-root", Input).value.strip().strip("/") or None
        if "opt-pattern" in self._edited:
            opts.target_date_pattern = self.query_one("#opt-pattern", Input).value.strip().strip("/") or None
        return opts.to_dict() != before

    def on_switch_changed(self, event: Switch.Changed) -> None:
        self.replan()

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id == "opt-policy":
            self.replan()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id in ("opt-root", "opt-pattern"):
            self._edited.add(event.input.id)
            self.replan()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "filter":
            self.render_plan()

    @work(exclusive=True, group="plan")
    async def replan(self) -> None:
        if not self._collect_options():
            return
        self.query_one("#plan-status", Static).update("Rebuilding plan…")
        await asyncio.to_thread(self.app.rebuild_plan)
        self.render_plan()

    # ------------------------------------------------------------------ rendering

    def render_plan(self) -> None:
        plan: MigrationPlan | None = self.app.state.plan
        if plan is None:
            return
        needle = self.query_one("#filter", Input).value.strip().lower()

        def match(*texts: str) -> bool:
            return not needle or any(needle in (t or "").lower() for t in texts)

        tp = plan.target_profile
        kinds = Counter(a.kind for a in plan.actions)
        self.query_one("#plan-status", Static).update(
            f"[b]{kinds[ActionKind.COPY]}[/] files to copy ({human_bytes(plan.total_copy_bytes)}), "
            f"[b]{kinds[ActionKind.SKIP]}[/] skipped, [b]{len(plan.clusters)}[/] duplicate clusters flagged · "
            f"target media root [b]{tp.media_root or '(selected folder)'}[/] / [b]{tp.date_pattern or '(flat)'}[/] ({tp.detected_from})"
        )
        self._render_trees(plan, match)
        self._render_roles(plan, match)
        self._render_dups(plan, match)
        self._render_layout(plan, match)
        self._render_manifest(plan, match)

    def _render_trees(self, plan: MigrationPlan, match) -> None:
        src_tree = self.query_one("#tree-source", Tree)
        src_tree.clear()
        src_tree.root.expand()
        folder_nodes: dict = {}
        for f in plan.source_profile.folders:
            if match(f.folder):
                _add_path(src_tree.root, f.folder or "(root)", folder_nodes, f"{f.role.value} · {f.media_count}")
        dst_tree = self.query_one("#tree-target", Tree)
        dst_tree.clear()
        dst_tree.root.expand()
        target_nodes: dict = {}
        counts: Counter[str] = Counter()
        for a in plan.actions:
            if a.kind is ActionKind.COPY and a.category in ("photo", "video", "sidecar") and match(a.target_path):
                counts[a.target_path.rsplit("/", 1)[0] if "/" in a.target_path else ""] += 1
        for folder, n in sorted(counts.items()):
            _add_path(dst_tree.root, folder or "(root)", target_nodes, f"+{n}")

    def _render_roles(self, plan: MigrationPlan, match) -> None:
        table = self.query_one("#roles-table", DataTable)
        table.clear()
        for profile in (plan.source_profile, plan.target_profile):
            for f in profile.folders[:MAX_ROWS]:
                if match(f.folder):
                    table.add_row(profile.repo, f.folder or "/", f.role.value, str(f.media_count),
                                  f.album_name or f.app_root)

    def _render_dups(self, plan: MigrationPlan, match) -> None:
        table = self.query_one("#dups-table", DataTable)
        table.clear()
        for c in plan.clusters[:MAX_ROWS]:
            paths = [f"{m.repo}:{m.path}" for m in c.members]
            if not match(*paths):
                continue
            others = [p for i, p in enumerate(paths) if i != c.primary_index]
            table.add_row(c.cluster_id, c.scope.value, c.basis.value, str(len(c.members)),
                          human_bytes(c.extra_bytes), paths[c.primary_index], " | ".join(others))

    def _render_layout(self, plan: MigrationPlan, match) -> None:
        layout = plan.layout
        summary = self.query_one("#layout-summary", Static)
        table = self.query_one("#layout-table", DataTable)
        table.clear()
        if layout is None:
            return
        folders = ", ".join(sorted(set(layout.folders.values())))
        projects = ", ".join(layout.project_roots) or "none"
        summary.update(
            f"Unified layout: [b]{'ON' if layout.enabled else 'OFF'}[/] · folders: {folders}\n"
            f"Protected project roots (moved intact): {projects} · "
            f"{len(layout.sanitized)} name(s) fixed for cross-cloud compatibility"
        )
        for ch in (layout.changes + layout.sanitized)[:MAX_ROWS]:
            if match(ch.before, ch.after):
                table.add_row(ch.before, ch.after, ch.reason)

    def _render_manifest(self, plan: MigrationPlan, match) -> None:
        table = self.query_one("#manifest-table", DataTable)
        table.clear()
        shown = 0
        for a in plan.actions:
            if shown >= MAX_ROWS:
                break
            if match(a.source_path, a.target_path, a.reason):
                table.add_row(a.kind.value, a.source_path, a.target_path, human_bytes(a.size), a.reason)
                shown += 1

    # ------------------------------------------------------------------ navigation

    def action_focus_filter(self) -> None:
        self.query_one("#filter", Input).focus()

    def action_back(self) -> None:
        self.app.pop_screen()

    def action_start(self) -> None:
        from .transfer import TransferScreen

        if self.app.state.plan is None:
            return
        self.app.push_screen(TransferScreen())

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "btn-back":
            self.action_back()
        elif event.button.id == "btn-start":
            self.action_start()
