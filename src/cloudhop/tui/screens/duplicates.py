"""Step 5 — Review Duplicates: every flagged cluster with exact paths in both clouds."""

from __future__ import annotations

from textual.app import ComposeResult
from textual.containers import Horizontal
from textual.screen import Screen
from textual.widgets import Button, DataTable, Footer, Header, Select, Static

from ...core.reports import human_bytes, save_duplicate_report
from ...models import DuplicateCluster, DuplicateScope
from ..widgets import StepBar

FILTERS = [
    ("All clusters", "all"),
    ("Cross-Repo", DuplicateScope.CROSS_REPO.value),
    ("Source Internal", DuplicateScope.SOURCE_INTERNAL.value),
    ("Target Internal", DuplicateScope.TARGET_INTERNAL.value),
    ("Unreviewed", "unreviewed"),
]


class DuplicateReviewScreen(Screen):
    BINDINGS = [("r", "mark_reviewed", "Mark reviewed"), ("e", "export", "Export .md"), ("n", "next", "Next")]

    def compose(self) -> ComposeResult:
        yield Header()
        yield StepBar(5)
        yield Static(
            "Duplicates are never deleted automatically. Review where every copy lives, then export the report.",
            classes="hint",
        )
        with Horizontal(classes="row"):
            yield Select(FILTERS, id="dup-filter", value="all", allow_blank=False)
            yield Static("", id="dup-count", classes="hint")
        yield DataTable(id="dup-review-table", cursor_type="row", zebra_stripes=True)
        yield Static("Select a cluster to see every location.", id="dup-detail")
        with Horizontal(classes="buttons"):
            yield Button("← Back", id="btn-back")
            yield Button("Mark Reviewed (R)", id="btn-reviewed")
            yield Button("Export Duplicate Review Report (.md)", id="btn-export")
            yield Button("Next: Optional Cleanup →", id="btn-next", variant="primary")
        yield Footer()

    def on_mount(self) -> None:
        self.clusters: list[DuplicateCluster] = self.app.state.store.get_clusters()
        table = self.query_one("#dup-review-table", DataTable)
        table.add_columns("✓", "Cluster", "Scope", "Match", "Copies", "Extra", "Primary location")
        self.refresh_table()

    def _visible(self) -> list[DuplicateCluster]:
        mode = self.query_one("#dup-filter", Select).selection
        if mode == "unreviewed":
            return [c for c in self.clusters if not c.reviewed]
        if mode in (None, "all"):
            return list(self.clusters)
        return [c for c in self.clusters if c.scope.value == mode]

    def refresh_table(self) -> None:
        table = self.query_one("#dup-review-table", DataTable)
        table.clear()
        visible = self._visible()
        for c in visible:
            table.add_row(
                "✓" if c.reviewed else "", c.cluster_id, c.scope.value, c.basis.value, str(len(c.members)),
                human_bytes(c.extra_bytes), f"{c.primary.repo}:{c.primary.path}", key=c.cluster_id,
            )
        reviewed = sum(1 for c in self.clusters if c.reviewed)
        self.query_one("#dup-count", Static).update(
            f"{len(visible)} shown · {len(self.clusters)} total · {reviewed} reviewed · "
            f"{human_bytes(sum(c.extra_bytes for c in self.clusters))} extra"
        )
        if visible:
            self.show_detail(visible[min(table.cursor_row, len(visible) - 1)])
        else:
            self.query_one("#dup-detail", Static).update("No clusters for this filter.")

    def _selected(self) -> DuplicateCluster | None:
        table = self.query_one("#dup-review-table", DataTable)
        if table.row_count == 0:
            return None
        key = table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value
        return next((c for c in self.clusters if c.cluster_id == key), None)

    def show_detail(self, c: DuplicateCluster) -> None:
        lines = [
            f"[b]{c.cluster_id}[/] · {c.scope.value} · match: {c.basis.value} · "
            f"{human_bytes(c.size)} × {len(c.members)} · {'reviewed' if c.reviewed else 'unreviewed'}"
        ]
        for i, m in enumerate(c.members):
            tag = "[b green]primary[/] " if i == c.primary_index else "        "
            lines.append(f"{tag}{m.repo:>6}: {m.path}   [dim]{m.folder_role or ''}[/]")
        if not c.basis.is_exact:
            lines.append("[yellow]Likely duplicate (clouds share no hash type) — please verify manually.[/]")
        self.query_one("#dup-detail", Static).update("\n".join(lines))

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        c = self._selected()
        if c:
            self.show_detail(c)

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id == "dup-filter":
            self.refresh_table()

    def action_mark_reviewed(self) -> None:
        c = self._selected()
        if c is None:
            return
        c.reviewed = not c.reviewed
        self.app.state.store.mark_cluster_reviewed(c.cluster_id, c.reviewed)
        self.refresh_table()

    def action_export(self) -> None:
        plan = self.app.state.store.load_plan()
        path = save_duplicate_report(plan)
        self.notify(f"Saved {path}")

    def action_next(self) -> None:
        from .cleanup import CleanupScreen

        self.app.push_screen(CleanupScreen())

    def on_button_pressed(self, event: Button.Pressed) -> None:
        bid = event.button.id
        if bid == "btn-back":
            self.app.pop_screen()
        elif bid == "btn-reviewed":
            self.action_mark_reviewed()
        elif bid == "btn-export":
            self.action_export()
        elif bid == "btn-next":
            self.action_next()
