"""Step 6 — Optional Source Cleanup: verified-only, folder-level, Trash first."""

from __future__ import annotations

from textual import work
from textual.app import ComposeResult
from textual.containers import Horizontal
from textual.screen import Screen
from textual.widgets import Button, Footer, Header, Label, SelectionList, Static, Switch
from textual.widgets.selection_list import Selection

from ...core.cleanup import build_cleanup_tree, execute_cleanup
from ...core.reports import human_bytes, save_reports
from ..widgets import StepBar


class CleanupScreen(Screen):
    BINDINGS = [("g", "toggle_granular", "Top-level / Subfolders")]

    def compose(self) -> ComposeResult:
        yield Header()
        yield StepBar(6)
        yield Static(
            "[b]Optional.[/] Choose source folders to clean up. Only files whose destination copy is "
            "checksum-verified (or exact duplicates verified on the destination) are removed. "
            "Everything else stays [b]PROTECTED[/].",
            classes="hint",
        )
        with Horizontal(id="cleanup-controls"):
            yield Label("Granular subfolders")
            yield Switch(value=False, id="opt-granular")
            yield Label("Move to Trash / Recycle Bin")
            yield Switch(value=True, id="opt-trash")
        yield SelectionList[str](id="cleanup-folders")
        yield Static("", id="cleanup-result")
        with Horizontal(classes="buttons"):
            yield Button("← Back", id="btn-back")
            yield Button("Clean Selected Folders", id="btn-clean", variant="warning")
            yield Button("Confirm Cleanup", id="btn-confirm-clean", disabled=True)
            yield Button("Finish & Save Reports", id="btn-finish", variant="primary")
        yield Footer()

    def on_mount(self) -> None:
        self._armed_folders: list[str] = []
        self.refresh_folders()

    # ------------------------------------------------------------------ folder list

    def refresh_folders(self) -> None:
        granular = self.query_one("#opt-granular", Switch).value
        selection = self.query_one("#cleanup-folders", SelectionList)
        selection.clear_options()
        actions = self.app.state.store.get_actions()
        for node in build_cleanup_tree(actions, granular=granular):
            badge = f"  [b red]⚠ {node.protected} unverified PROTECTED[/]" if node.protected else ""
            prompt = (
                f"{node.label}  —  {node.deletable}/{node.total} removable "
                f"({node.verified} verified, {node.dup_verified} exact-dup verified, "
                f"{human_bytes(node.deletable_bytes)}){badge}"
            )
            selection.add_option(Selection(prompt, node.path, disabled=node.deletable == 0))
        self.disarm()

    def disarm(self) -> None:
        self._armed_folders = []
        confirm = self.query_one("#btn-confirm-clean", Button)
        confirm.disabled = True
        confirm.label = "Confirm Cleanup"

    def on_selection_list_selected_changed(self, event: SelectionList.SelectedChanged) -> None:
        self.disarm()

    def on_switch_changed(self, event: Switch.Changed) -> None:
        if event.switch.id == "opt-granular":
            self.refresh_folders()
        else:
            self.disarm()

    def action_toggle_granular(self) -> None:
        switch = self.query_one("#opt-granular", Switch)
        switch.value = not switch.value

    # ------------------------------------------------------------------ two-step confirmation

    def arm(self) -> None:
        folders = list(self.query_one("#cleanup-folders", SelectionList).selected)
        if not folders:
            self.notify("Select at least one folder first.", severity="warning")
            return
        granular = self.query_one("#opt-granular", Switch).value
        nodes = {n.path: n for n in build_cleanup_tree(self.app.state.store.get_actions(), granular=granular)}
        removable = sum(nodes[f].deletable for f in folders if f in nodes)
        protected = sum(nodes[f].protected for f in folders if f in nodes)
        trash = self.query_one("#opt-trash", Switch).value
        self._armed_folders = folders
        confirm = self.query_one("#btn-confirm-clean", Button)
        confirm.label = f"Confirm: {'Trash' if trash else 'PERMANENTLY delete'} {removable} file(s)"
        confirm.disabled = False
        self.query_one("#cleanup-result", Static).update(
            f"Armed: {len(folders)} folder(s), {removable} verified file(s) will be "
            f"{'moved to Trash / Recycle Bin' if trash else '[b red]deleted permanently[/]'}; "
            f"{protected} protected file(s) will be kept. Press [b]Confirm[/] to proceed."
        )

    @work(exclusive=True, group="cleanup")
    async def run_cleanup(self) -> None:
        folders = list(self._armed_folders)
        self.disarm()
        if not folders:
            return
        state = self.app.state
        granular = self.query_one("#opt-granular", Switch).value
        trash = self.query_one("#opt-trash", Switch).value
        self.query_one("#btn-clean", Button).disabled = True
        source, _ = await self.app.repos()
        result = await execute_cleanup(state.store, source, folders, use_trash=trash, granular=granular)
        self.query_one("#btn-clean", Button).disabled = False
        lines = [f"[b green]{len(result.deleted)} file(s) cleaned up[/]; {len(result.protected)} protected; "
                 f"{len(result.failed)} failed."]
        lines += [f"[dim]{n}[/]" for n in result.notes]
        lines += [f"[red]failed[/] {p}: {e}" for p, e in result.failed[:5]]
        lines += [f"[yellow]protected[/] {p} ({why})" for p, why in result.protected[:5]]
        self.query_one("#cleanup-result", Static).update("\n".join(lines))
        self.refresh_folders()

    def finish(self) -> None:
        plan = self.app.state.store.load_plan()
        paths = save_reports(plan)
        self.query_one("#cleanup-result", Static).update(
            "Reports saved:\n" + "\n".join(f"  {p}" for p in paths.values()) + "\nPress Ctrl+Q to exit."
        )
        self.notify("Migration complete. Reports saved.")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        bid = event.button.id
        if bid == "btn-back":
            self.app.pop_screen()
        elif bid == "btn-clean":
            self.arm()
        elif bid == "btn-confirm-clean":
            self.run_cleanup()
        elif bid == "btn-finish":
            self.finish()
