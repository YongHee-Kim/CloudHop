"""Step 1 — Connect: rclone status, remote pickers, connect new cloud, demo, resume."""

from __future__ import annotations

from textual import work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.screen import Screen
from textual.widgets import Button, DataTable, Footer, Header, Input, Label, Select, Static

from ...core.demo import create_demo_sandbox
from ...core.pipeline import resolve_spec
from ...core.reports import human_bytes
from ...core.session import SessionStore, list_sessions
from ...rclone.backend import RcloneRepo
from ...rclone.conventions import display_name
from ...rclone.runner import (
    config_create_interactive,
    config_interactive,
    find_rclone,
    install_hint,
    is_remote_spec,
    list_remotes,
    rclone_version,
    remote_config_issue,
    remote_name,
)
from ..widgets import StepBar

LOCAL = "__local__"
NEW_CLOUD_TYPES = [
    ("Microsoft OneDrive", "onedrive"),
    ("Google Drive", "drive"),
    ("Dropbox", "dropbox"),
    ("Box", "box"),
    ("pCloud", "pcloud"),
    ("Other cloud (full rclone config)", "__other__"),
]


class ConnectScreen(Screen):
    BINDINGS = [
        ("s", "swap", "Swap"),
        ("d", "demo", "Demo Sandbox"),
        ("n", "next", "Next"),
    ]

    def compose(self) -> ComposeResult:
        yield Header()
        yield StepBar(1)
        yield Static("Checking rclone…", id="rclone-status")
        with Vertical(id="body"):
            with Horizontal(classes="row"):
                for side, title in (("src", "Source (move FROM)"), ("dst", "Destination (move TO)")):
                    with Vertical(classes="side-panel"):
                        yield Label(title, classes="panel-title")
                        yield Select([("Local folder (enter path below)", LOCAL)], id=f"{side}-remote",
                                     prompt="Choose a cloud…")
                        yield Input(placeholder="Path inside the cloud (blank = whole drive) or local folder",
                                    id=f"{side}-path")
                        yield Static("", id=f"{side}-quota", classes="hint")
            with Horizontal(id="connect-new"):
                yield Label("+ Connect New Cloud:", classes="panel-title")
                yield Select(NEW_CLOUD_TYPES, id="new-type", value="onedrive", allow_blank=False)
                yield Input(placeholder="remote name e.g. onedrive", id="new-name")
                yield Button("Connect (opens browser)", id="btn-connect")
            with Vertical(id="sessions-panel"):
                yield Label("Recent / resumable sessions", classes="panel-title")
                yield DataTable(id="sessions-table", cursor_type="row", zebra_stripes=True)
        with Horizontal(classes="buttons"):
            yield Button("Swap (S)", id="btn-swap")
            yield Button("Load Demo Sandbox (D)", id="btn-demo")
            yield Button("Resume Selected Session", id="btn-resume")
            yield Button("Next: Scan & Compare →", id="btn-next", variant="primary")
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one("#sessions-table", DataTable)
        table.add_columns("Plan", "Source", "Destination", "State", "Verified", "Failed", "Remaining", "Updated")
        self.refresh_sessions()
        self.load_rclone_status()

    # ------------------------------------------------------------------ rclone status / remotes

    @work(exclusive=True, group="status")
    async def load_rclone_status(self) -> None:
        state = self.app.state
        status = self.query_one("#rclone-status", Static)
        binary = find_rclone()
        state.rclone_path = binary
        if binary is None:
            status.update(
                "[b red]rclone not found.[/] Install it once, then press [b]Ctrl+Q[/] and relaunch:  "
                f"[b]{install_hint()}[/]   (see README › Installing rclone).  "
                "The Demo Sandbox (D) still works without rclone."
            )
            state.remotes = []
        else:
            try:
                state.rclone_version = await rclone_version(binary)
                state.remotes = await list_remotes(binary)
            except Exception as exc:  # noqa: BLE001
                status.update(f"[b red]rclone found at {binary} but failed:[/] {exc}")
                return
            names = ", ".join(f"{r.name} ({display_name(r.type)})" for r in state.remotes) or "none yet"
            warnings = []
            for r in state.remotes:
                issue = await remote_config_issue(binary, r.name, r.type)
                if issue:
                    warnings.append(f"[b yellow]⚠ {r.name}:[/] {issue}")
            status.update(
                f"[b green]✓ {state.rclone_version}[/]  [dim]{binary}[/]\nConfigured clouds: {names}"
                + ("\n" + "\n".join(warnings) if warnings else "")
            )
        self._populate_remote_selects()

    def _populate_remote_selects(self) -> None:
        state = self.app.state
        options = [(f"{r.name}: ({display_name(r.type)})", f"{r.name}:") for r in state.remotes]
        options.append(("Local folder (enter path below)", LOCAL))
        for side, preset in (("src", state.preset_source), ("dst", state.preset_target)):
            select = self.query_one(f"#{side}-remote", Select)
            current = select.selection
            select.set_options(options)
            if preset:
                self._apply_spec(side, preset)
            elif current is not None and any(v == current for _, v in options):
                select.value = current
        state.preset_source = state.preset_target = None

    def _apply_spec(self, side: str, spec: str) -> None:
        select = self.query_one(f"#{side}-remote", Select)
        path = self.query_one(f"#{side}-path", Input)
        if is_remote_spec(spec):
            name = remote_name(spec) or ""
            values = {f"{r.name}:" for r in self.app.state.remotes}
            if f"{name}:" in values:
                select.value = f"{name}:"
                path.value = spec.split(":", 1)[1]
                return
        select.value = LOCAL
        path.value = spec

    def _spec_for(self, side: str) -> str | None:
        select = self.query_one(f"#{side}-remote", Select)
        path = self.query_one(f"#{side}-path", Input).value.strip()
        value = select.selection
        if value is None:
            return None
        if value == LOCAL:
            return path or None
        return f"{value}{path.lstrip('/')}"

    # ------------------------------------------------------------------ quota

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id in ("src-remote", "dst-remote"):
            self.refresh_quota(event.select.id[:3])

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id in ("src-path", "dst-path"):
            self.refresh_quota(event.input.id[:3])

    def refresh_quota(self, side: str) -> None:
        if side == "src":
            self._quota_src()
        else:
            self._quota_dst()

    @work(exclusive=True, group="quota-src")
    async def _quota_src(self) -> None:
        await self._show_quota("src")

    @work(exclusive=True, group="quota-dst")
    async def _quota_dst(self) -> None:
        await self._show_quota("dst")

    async def _show_quota(self, side: str) -> None:
        label = self.query_one(f"#{side}-quota", Static)
        spec = self._spec_for(side)
        if not spec:
            label.update("")
            return
        label.update("checking free space (rclone about)…")
        try:
            repo_spec = await resolve_spec(spec, "source", remotes=self.app.state.remotes)
            client = await self.app.get_client()
            about = await RcloneRepo(repo_spec, client).about()
            label.update(
                f"{repo_spec.display} — used {human_bytes(about.get('used'))}, "
                f"free {human_bytes(about.get('free'))} of {human_bytes(about.get('total'))}"
            )
        except Exception as exc:  # noqa: BLE001
            label.update(f"[yellow]quota unavailable: {exc}[/]")

    # ------------------------------------------------------------------ sessions

    def refresh_sessions(self) -> None:
        table = self.query_one("#sessions-table", DataTable)
        table.clear()
        for s in list_sessions()[:50]:
            table.add_row(
                s.plan_id, s.source_fs, s.target_fs, s.state, str(s.counts.get("verified", 0)),
                str(s.counts.get("failed", 0)), str(s.remaining), s.updated_at[:19].replace("T", " "),
                key=s.plan_id,
            )

    # ------------------------------------------------------------------ actions

    def action_swap(self) -> None:
        src_sel, dst_sel = self.query_one("#src-remote", Select), self.query_one("#dst-remote", Select)
        src_in, dst_in = self.query_one("#src-path", Input), self.query_one("#dst-path", Input)
        a, b = src_sel.selection, dst_sel.selection
        src_sel.value = b if b is not None else Select.NULL
        dst_sel.value = a if a is not None else Select.NULL
        src_in.value, dst_in.value = dst_in.value, src_in.value

    def action_demo(self) -> None:
        od, gd = create_demo_sandbox()
        self._apply_spec("src", str(od))
        self._apply_spec("dst", str(gd))
        self.notify("Demo Sandbox ready: OneDrive_Demo → GoogleDrive_Demo (local folders, no login needed)")

    async def action_next(self) -> None:
        from .scan import ScanScreen

        src, dst = self._spec_for("src"), self._spec_for("dst")
        if not src or not dst:
            self.notify("Choose both a Source and a Destination.", severity="warning")
            return
        state = self.app.state
        try:
            state.source_spec = await resolve_spec(src, "source", remotes=state.remotes)
            state.target_spec = await resolve_spec(dst, "target", remotes=state.remotes)
        except Exception as exc:  # noqa: BLE001
            self.notify(f"Cannot resolve repositories: {exc}", severity="error")
            return
        if state.source_spec.fs.rstrip("/\\") == state.target_spec.fs.rstrip("/\\"):
            self.notify("Source and Destination must differ.", severity="warning")
            return
        needs_rclone = any(s.backend_type != "local" for s in (state.source_spec, state.target_spec))
        if needs_rclone and state.rclone_path is None:
            self.notify(f"Cloud remotes need rclone. Install it with: {install_hint()}", severity="error")
            return
        state.store = None
        self.app.push_screen(ScanScreen())

    def connect_new_cloud(self) -> None:
        binary = self.app.state.rclone_path
        if binary is None:
            self.notify(f"Install rclone first: {install_hint()}", severity="error")
            return
        backend = self.query_one("#new-type", Select).selection or "onedrive"
        name = self.query_one("#new-name", Input).value.strip() or (
            "gdrive" if backend == "drive" else str(backend)
        )
        try:
            with self.app.suspend():
                print(f"\n=== CloudHop: connecting '{name}' via rclone. Your browser will open to sign in. ===\n")
                if backend == "__other__":
                    code = config_interactive(binary)
                else:
                    code = config_create_interactive(binary, name, str(backend))
        except Exception as exc:  # noqa: BLE001
            self.notify(f"rclone config failed: {exc}", severity="error")
            return
        if code == 0:
            self.notify(f"Connected '{name}'.")
        else:
            self.notify(f"rclone config exited with code {code}", severity="warning")
        self.load_rclone_status()

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        bid = event.button.id
        if bid == "btn-swap":
            self.action_swap()
        elif bid == "btn-demo":
            self.action_demo()
        elif bid == "btn-next":
            await self.action_next()
        elif bid == "btn-connect":
            self.connect_new_cloud()
        elif bid == "btn-resume":
            table = self.query_one("#sessions-table", DataTable)
            if table.row_count == 0:
                self.notify("No saved sessions yet.", severity="warning")
                return
            row_key = table.coordinate_to_cell_key(table.cursor_coordinate).row_key
            self.app.resume_session(SessionStore.for_plan_id(str(row_key.value)))

    def on_screen_resume(self) -> None:
        self.refresh_sessions()
