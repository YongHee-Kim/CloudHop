"""Step 4 — Transfer & Verify: live rclone transfer dashboard."""

from __future__ import annotations

from textual import work
from textual.app import ComposeResult
from textual.containers import Horizontal
from textual.screen import Screen
from textual.widgets import Button, Footer, Header, Log, ProgressBar, Static

from ...core.reports import human_bytes
from ...core.session import SessionStore
from ...core.transfer import TransferEngine, TransferProgress
from ...models import ActionStatus
from ..widgets import StepBar


def _eta(seconds: float | None) -> str:
    if seconds is None:
        return "-"
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}h{m:02d}m" if h else f"{m}m{s:02d}s"


class TransferScreen(Screen):
    BINDINGS = [("p", "toggle_pause", "Pause/Resume"), ("n", "next", "Next")]

    def compose(self) -> ComposeResult:
        yield Header()
        yield StepBar(4)
        yield Static("", id="transfer-title", classes="title")
        yield ProgressBar(total=1000, id="transfer-progress", show_eta=False)
        yield Static("", id="transfer-stats")
        yield Log(id="transfer-log", highlight=False)
        with Horizontal(classes="buttons"):
            yield Button("Pause (P)", id="btn-pause")
            yield Button("Cancel (resumable)", id="btn-cancel", variant="warning")
            yield Button("Retry Failed", id="btn-retry", disabled=True)
            yield Button("Next: Review Duplicates →", id="btn-next", variant="primary", disabled=True)
        yield Footer()

    def on_mount(self) -> None:
        self.engine: TransferEngine | None = None
        self._logged_failures: set[str] = set()
        state = self.app.state
        if state.store is None:
            state.store = SessionStore.create(state.plan)
        self.query_one("#transfer-title", Static).update(
            f"{state.source_spec.name}  →  {state.target_spec.name}   ·   session {state.store.plan_id}"
        )
        log = self.query_one("#transfer-log", Log)
        log.write_line(f"Session database: {state.store.path}")
        log.write_line("Streaming cloud-to-cloud through rclone (no local disk staging).")
        self.run_transfer(retry_failed=False)

    # ------------------------------------------------------------------ worker

    @work(exclusive=True, group="transfer")
    async def run_transfer(self, retry_failed: bool) -> None:
        state = self.app.state
        log = self.query_one("#transfer-log", Log)
        self._set_running(True)
        try:
            source, target = await self.app.repos()
            self.engine = TransferEngine(
                state.store, source, target,
                concurrency=self.app.config.concurrency,
                on_progress=self.update_progress,
                rules=state.rules,
            )
            progress = await self.engine.run(retry_failed=retry_failed)
        except Exception as exc:  # noqa: BLE001
            log.write_line(f"ERROR: {type(exc).__name__}: {exc}")
            self._set_running(False)
            return
        state.plan = state.store.load_plan()
        if progress.cancelled:
            log.write_line("Cancelled. Verified files are saved; resume any time from Step 1 › Recent sessions.")
        else:
            log.write_line(
                f"Finished: {progress.verified} verified, {progress.skipped} skipped, {progress.failed} failed."
            )
            if progress.manifest_written:
                log.write_line("Wrote .cloudhop/layout.json to the destination.")
        self._set_running(False, failed=progress.failed)

    def _set_running(self, running: bool, failed: int = 0) -> None:
        self.query_one("#btn-pause", Button).disabled = not running
        self.query_one("#btn-cancel", Button).disabled = not running
        self.query_one("#btn-retry", Button).disabled = running or failed == 0
        self.query_one("#btn-next", Button).disabled = running

    def update_progress(self, p: TransferProgress) -> None:
        self.query_one("#transfer-progress", ProgressBar).update(progress=int(p.fraction * 1000))
        state = "[b yellow]PAUSED[/]" if p.paused else ("[b]cancelling…[/]" if p.cancelled and not p.finished else "")
        self.query_one("#transfer-stats", Static).update(
            f"{state}\n"
            f"Verified [b green]{p.verified}[/] / {p.total_copies}   ·   failed [b red]{p.failed}[/]   ·   "
            f"pending {p.pending}   ·   skipped exact duplicates {p.skipped} "
            f"(verified on destination: {p.dup_verified})\n"
            f"{human_bytes(p.bytes_done + p.live_bytes)} of {human_bytes(p.bytes_total)}   ·   "
            f"{human_bytes(p.speed)}/s   ·   ETA {_eta(p.eta_seconds)}\n"
            f"In flight: {', '.join(p.current[-4:]) or '-'}"
        )
        if p.last_error and p.last_error not in self._logged_failures:
            self._logged_failures.add(p.last_error)
            self.query_one("#transfer-log", Log).write_line(f"FAILED {p.last_error}")

    # ------------------------------------------------------------------ actions

    def action_toggle_pause(self) -> None:
        if self.engine is None or self.query_one("#btn-pause", Button).disabled:
            return
        button = self.query_one("#btn-pause", Button)
        if self.engine.paused:
            self.engine.resume()
            button.label = "Pause (P)"
        else:
            self.engine.pause()
            button.label = "Resume (P)"
        self.update_progress(self.engine.progress)

    def action_next(self) -> None:
        from .duplicates import DuplicateReviewScreen

        if self.query_one("#btn-next", Button).disabled:
            return
        self.app.push_screen(DuplicateReviewScreen())

    def on_button_pressed(self, event: Button.Pressed) -> None:
        bid = event.button.id
        if bid == "btn-pause":
            self.action_toggle_pause()
        elif bid == "btn-cancel" and self.engine is not None:
            self.engine.cancel()
        elif bid == "btn-retry":
            failed = self.app.state.store.counts().get(ActionStatus.FAILED.value, 0)
            self.query_one("#transfer-log", Log).write_line(f"Retrying {failed} failed file(s)…")
            self.query_one("#btn-pause", Button).label = "Pause (P)"
            self.run_transfer(retry_failed=True)
        elif bid == "btn-next":
            self.action_next()
