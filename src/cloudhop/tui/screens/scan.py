"""Step 2 — Scan & Compare: concurrent dual-repo scan and side-by-side summary."""

from __future__ import annotations

import asyncio

from rich.table import Table
from textual import work
from textual.app import ComposeResult
from textual.containers import Horizontal, VerticalScroll
from textual.screen import Screen
from textual.widgets import Button, Footer, Header, Static

from ...core.media import is_media_name
from ...core.pipeline import ScanResult, scan_repository
from ...core.reports import human_bytes
from ...models import DuplicateScope, FolderRole
from ..widgets import StepBar


def comparison_table(app_state) -> Table:
    s: ScanResult = app_state.source_scan
    t: ScanResult = app_state.target_scan
    plan = app_state.plan
    sp, tp = plan.source_profile, plan.target_profile
    table = Table(title="Side-by-side comparison", expand=True, show_lines=False)
    table.add_column("Metric", style="bold")
    table.add_column(f"Source — {app_state.source_spec.name}")
    table.add_column(f"Destination — {app_state.target_spec.name}")

    def media_count(res: ScanResult) -> int:
        return sum(1 for i in res.items if is_media_name(i.name))

    s_roles, t_roles = sp.role_counts(), tp.role_counts()
    table.add_row("Total files", str(len(s.items)), str(len(t.items)))
    table.add_row("Total size", human_bytes(s.total_bytes), human_bytes(t.total_bytes))
    table.add_row("Photos & videos", str(media_count(s)), str(media_count(t)))
    table.add_row("Detected media root", sp.media_root, f"{tp.media_root or '(selected folder)'}  ({tp.detected_from})")
    table.add_row("Date folder pattern", sp.date_pattern or "(flat)", tp.date_pattern or "(flat)")
    for role in FolderRole:
        table.add_row(f"Media in {role.value}", str(s_roles[role.value]), str(t_roles[role.value]))
    table.add_row("Takeout JSON capture dates", str(s.takeout_dates), str(t.takeout_dates))
    table.add_row(".cloudhop/layout.json", "found" if s.manifest else "—", "found" if t.manifest else "—")
    free = (t.about or {}).get("free")
    table.add_row("Free space", human_bytes((s.about or {}).get("free")), human_bytes(free))

    clusters = plan.clusters
    by_scope = {sc: sum(1 for c in clusters if c.scope is sc) for sc in DuplicateScope}
    table.add_section()
    table.add_row("Duplicate clusters (cross-repo)", str(by_scope[DuplicateScope.CROSS_REPO]), "")
    table.add_row("Duplicate clusters (internal)", str(by_scope[DuplicateScope.SOURCE_INTERNAL]),
                  str(by_scope[DuplicateScope.TARGET_INTERNAL]))
    table.add_row("Project folders detected", str(len(plan.layout.project_roots) if plan.layout else 0), "")
    table.add_row("Planned copies", f"{len(plan.copy_actions)} ({human_bytes(plan.total_copy_bytes)})", "")
    table.add_row("Exact duplicates to skip", str(len(plan.skip_actions)), "")
    if free is not None and plan.total_copy_bytes > free:
        table.add_row("[b red]Warning[/]", "", "[b red]not enough free space at destination[/]")
    return table


class ScanScreen(Screen):
    BINDINGS = [("escape", "back", "Back"), ("n", "next", "Next")]

    def compose(self) -> ComposeResult:
        yield Header()
        yield StepBar(2)
        yield Static("Source: waiting…", id="scan-src", classes="scan-status")
        yield Static("Destination: waiting…", id="scan-dst", classes="scan-status")
        with VerticalScroll(id="scan-summary"):
            yield Static("", id="scan-table")
        with Horizontal(classes="buttons"):
            yield Button("← Back", id="btn-back")
            yield Button("Rescan", id="btn-rescan")
            yield Button("Next: Plan & Organize →", id="btn-next", variant="primary", disabled=True)
        yield Footer()

    def on_mount(self) -> None:
        self.run_scan()

    @work(exclusive=True, group="scan")
    async def run_scan(self) -> None:
        state = self.app.state
        self.query_one("#btn-next", Button).disabled = True
        src_label = self.query_one("#scan-src", Static)
        dst_label = self.query_one("#scan-dst", Static)
        try:
            source, target = await self.app.repos()
        except Exception as exc:  # noqa: BLE001
            src_label.update(f"[red]Could not start rclone: {exc}[/]")
            return
        src_label.update(f"Source {source.spec.name}: starting…")
        dst_label.update(f"Destination {target.spec.name}: starting…")
        s, t = await asyncio.gather(
            scan_repository(source, on_status=lambda m: src_label.update(f"Source {source.spec.name}: {m}")),
            scan_repository(target, on_status=lambda m: dst_label.update(f"Destination {target.spec.name}: {m}")),
        )
        if s.error or t.error:
            self.query_one("#scan-table", Static).update(
                f"[b red]Scan failed.[/]\nSource: {s.error or 'ok'}\nDestination: {t.error or 'ok'}"
            )
            return
        state.source_scan, state.target_scan = s, t
        if t.manifest:
            if t.manifest.get("media_root") and not state.options.target_media_root:
                self.notify(f"Destination layout.json found: media root '{t.manifest['media_root']}'")
        await asyncio.to_thread(self.app.rebuild_plan)
        self.query_one("#scan-table", Static).update(comparison_table(state))
        self.query_one("#btn-next", Button).disabled = False

    def action_back(self) -> None:
        self.app.pop_screen()

    def action_next(self) -> None:
        from .plan import PlanScreen

        if self.app.state.plan is None:
            return
        self.app.push_screen(PlanScreen())

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "btn-back":
            self.action_back()
        elif event.button.id == "btn-rescan":
            self.run_scan()
        elif event.button.id == "btn-next":
            self.action_next()
