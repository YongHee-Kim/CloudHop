"""Headless Textual Pilot test of the full 6-step wizard on the Demo Sandbox."""

from __future__ import annotations

import pytest
from textual.widgets import Button, DataTable, Select, SelectionList, Switch

from cloudhop.core.session import list_sessions
from cloudhop.rclone.backend import LocalPythonClient
from cloudhop.tui.app import CloudHopApp
from cloudhop.tui.screens.cleanup import CleanupScreen
from cloudhop.tui.screens.connect import LOCAL, ConnectScreen
from cloudhop.tui.screens.duplicates import DuplicateReviewScreen
from cloudhop.tui.screens.plan import PlanScreen
from cloudhop.tui.screens.scan import ScanScreen
from cloudhop.tui.screens.transfer import TransferScreen


@pytest.fixture(autouse=True)
def no_rclone(monkeypatch):
    # Hermetic: the wizard runs against the pure-Python local client.
    monkeypatch.setenv("CLOUDHOP_RCLONE", "")


async def wait_for(pilot, predicate, timeout: float = 20.0):
    for _ in range(int(timeout / 0.05)):
        if predicate():
            return
        await pilot.pause(0.05)
    raise AssertionError("condition not reached")


async def test_full_six_step_wizard(sandbox):
    od, gd = sandbox
    app = CloudHopApp(client_factory=LocalPythonClient, source=str(od), target=str(gd))
    async with app.run_test(size=(160, 50)) as pilot:
        # Step 1 — Connect
        await wait_for(pilot, lambda: isinstance(app.screen, ConnectScreen))
        screen = app.screen
        await wait_for(pilot, lambda: screen.query_one("#src-remote", Select).selection == LOCAL)
        assert screen.query_one("#src-path").value == str(od)
        screen.action_swap()
        assert screen.query_one("#src-path").value == str(gd)
        screen.action_swap()
        await pilot.click("#btn-next")

        # Step 2 — Scan & Compare
        await wait_for(pilot, lambda: isinstance(app.screen, ScanScreen))
        await wait_for(pilot, lambda: not app.screen.query_one("#btn-next", Button).disabled)
        assert app.state.plan is not None and len(app.state.source_scan.items) == 30
        await pilot.click("#btn-next")

        # Step 3 — Plan & Organize (toggle a switch -> live replan)
        await wait_for(pilot, lambda: isinstance(app.screen, PlanScreen))
        plan_screen = app.screen
        assert plan_screen.query_one("#manifest-table", DataTable).row_count == len(app.state.plan.actions)
        plan_screen.query_one("#opt-unified", Switch).value = False
        await wait_for(pilot, lambda: app.state.plan.options.unified_layout is False
                       and any(a.target_path == "Downloads/setup.exe" for a in app.state.plan.actions))
        plan_screen.query_one("#opt-unified", Switch).value = True
        await wait_for(pilot, lambda: any(a.target_path == "05_Apps_and_Installers/setup.exe"
                                          for a in app.state.plan.actions))
        plan_screen.query_one("#filter").value = "Kyoto"
        await wait_for(pilot, lambda: plan_screen.query_one("#manifest-table", DataTable).row_count == 3)
        await pilot.click("#btn-start")

        # Step 4 — Transfer & Verify
        await wait_for(pilot, lambda: isinstance(app.screen, TransferScreen))
        await wait_for(pilot, lambda: not app.screen.query_one("#btn-next", Button).disabled, timeout=60)
        counts = app.state.store.counts()
        assert counts["failed"] == 0 and counts["verified"] == len(app.state.plan.copy_actions)
        await pilot.click("#btn-next")

        # Step 5 — Review Duplicates
        await wait_for(pilot, lambda: isinstance(app.screen, DuplicateReviewScreen))
        dup = app.screen
        assert dup.query_one("#dup-review-table", DataTable).row_count == 3
        await pilot.press("r")
        assert sum(c.reviewed for c in app.state.store.get_clusters()) == 1
        dup.query_one("#dup-filter", Select).value = "unreviewed"
        await wait_for(pilot, lambda: dup.query_one("#dup-review-table", DataTable).row_count == 2)
        await pilot.click("#btn-export")
        await pilot.click("#btn-next")

        # Step 6 — Optional Source Cleanup (two-step confirmation with a separate button)
        await wait_for(pilot, lambda: isinstance(app.screen, CleanupScreen))
        cleanup = app.screen
        confirm = cleanup.query_one("#btn-confirm-clean", Button)
        assert confirm.disabled
        folders = cleanup.query_one("#cleanup-folders", SelectionList)
        folders.select("Downloads")
        await pilot.pause()
        cleanup.query_one("#btn-clean", Button).press()
        await pilot.pause(0.3)
        assert not confirm.disabled
        # Changing the selection disarms the confirm button.
        folders.select("Music")
        await pilot.pause()
        assert confirm.disabled
        cleanup.query_one("#btn-clean", Button).press()
        await pilot.pause(0.3)
        assert "4 file(s)" in str(confirm.label)
        confirm.press()
        await wait_for(pilot, lambda: app.state.store.counts()["cleaned_up"] == 4)
        assert not (od / "Downloads" / "setup.exe").exists()
        assert any((od / ".cloudhop" / "trash").rglob("setup.exe"))  # Trash default
        await pilot.click("#btn-finish")
        await pilot.pause()

    assert list_sessions()[0].counts["cleaned_up"] == 4


async def test_demo_button_and_resume_flow(sandbox, tmp_path, monkeypatch):
    monkeypatch.setenv("CLOUDHOP_HOME", str(tmp_path / "home2"))
    app = CloudHopApp(client_factory=LocalPythonClient)
    async with app.run_test(size=(160, 50)) as pilot:
        await wait_for(pilot, lambda: isinstance(app.screen, ConnectScreen))
        await pilot.press("d")
        screen = app.screen
        assert screen.query_one("#src-path").value.endswith("OneDrive_Demo")
        assert screen.query_one("#dst-path").value.endswith("GoogleDrive_Demo")
        await pilot.press("n")
        await wait_for(pilot, lambda: isinstance(app.screen, ScanScreen))
        await wait_for(pilot, lambda: not app.screen.query_one("#btn-next", Button).disabled)
        await pilot.press("n")
        await wait_for(pilot, lambda: isinstance(app.screen, PlanScreen))
        await pilot.press("t")
        await wait_for(pilot, lambda: isinstance(app.screen, TransferScreen))
        await wait_for(pilot, lambda: not app.screen.query_one("#btn-next", Button).disabled, timeout=60)
        plan_id = app.state.store.plan_id

    # A fresh app can resume the saved session straight into Step 4.
    app2 = CloudHopApp(client_factory=LocalPythonClient, resume_plan_id=plan_id)
    async with app2.run_test(size=(160, 50)) as pilot:
        await wait_for(pilot, lambda: isinstance(app2.screen, TransferScreen))
        await wait_for(pilot, lambda: not app2.screen.query_one("#btn-next", Button).disabled, timeout=60)
        assert app2.state.store.counts()["failed"] == 0
