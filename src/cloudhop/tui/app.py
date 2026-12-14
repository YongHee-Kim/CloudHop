"""CloudHopApp: the six-step Textual migration wizard."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

from textual.app import App

from ..config import OrganizationRules, load_config, load_rules
from ..core.comparator import build_plan
from ..core.pipeline import ScanResult, make_client
from ..core.session import SessionStore
from ..models import MigrationPlan, PlanOptions
from ..rclone.backend import RcloneClient, RcloneRepo, RepoSpec
from ..rclone.runner import RemoteInfo


@dataclass
class WizardState:
    rclone_path: str | None = None
    rclone_version: str = ""
    remotes: list[RemoteInfo] = field(default_factory=list)
    source_spec: RepoSpec | None = None
    target_spec: RepoSpec | None = None
    source_scan: ScanResult | None = None
    target_scan: ScanResult | None = None
    options: PlanOptions = field(default_factory=PlanOptions)
    rules: OrganizationRules = field(default_factory=OrganizationRules)
    plan: MigrationPlan | None = None
    store: SessionStore | None = None
    preset_source: str | None = None
    preset_target: str | None = None


class CloudHopApp(App):
    CSS_PATH = "styles.tcss"
    TITLE = "CloudHop"
    SUB_TITLE = "rclone-powered cloud-to-cloud migration"
    BINDINGS = [("ctrl+q", "quit", "Quit")]

    def __init__(
        self,
        *,
        client_factory: Callable[[], RcloneClient] | None = None,
        source: str | None = None,
        target: str | None = None,
        resume_plan_id: str | None = None,
    ) -> None:
        super().__init__()
        self.client_factory = client_factory or make_client
        self.config = load_config()
        self.state = WizardState(rules=load_rules(), preset_source=source, preset_target=target)
        self._client: RcloneClient | None = None
        self.resume_plan_id = resume_plan_id

    # ------------------------------------------------------------------ lifecycle

    def on_mount(self) -> None:
        from .screens.connect import ConnectScreen

        self.push_screen(ConnectScreen())
        if self.resume_plan_id:
            self.call_later(self.resume_session, SessionStore.for_plan_id(self.resume_plan_id))

    async def get_client(self) -> RcloneClient:
        if self._client is None:
            client = self.client_factory()
            await client.start()
            self._client = client
        return self._client

    async def reset_client(self) -> None:
        """Restart the transport (e.g. after a new remote was configured)."""
        if self._client is not None:
            await self._client.close()
            self._client = None

    async def on_unmount(self) -> None:
        if self._client is not None:
            await self._client.close()
            self._client = None

    # ------------------------------------------------------------------ helpers

    async def repos(self) -> tuple[RcloneRepo, RcloneRepo]:
        client = await self.get_client()
        assert self.state.source_spec and self.state.target_spec
        return RcloneRepo(self.state.source_spec, client), RcloneRepo(self.state.target_spec, client)

    def rebuild_plan(self) -> MigrationPlan:
        s, t = self.state.source_scan, self.state.target_scan
        assert s is not None and t is not None and self.state.source_spec and self.state.target_spec
        self.state.plan = build_plan(
            s.items,
            t.items,
            source_fs=self.state.source_spec.fs,
            target_fs=self.state.target_spec.fs,
            source_type=self.state.source_spec.backend_type,
            target_type=self.state.target_spec.backend_type,
            options=self.state.options,
            rules=self.state.rules,
            target_manifest=t.manifest,
        )
        self.state.store = None
        return self.state.plan

    def resume_session(self, store: SessionStore) -> None:
        from .screens.transfer import TransferScreen

        try:
            plan = store.load_plan()
        except Exception as exc:  # noqa: BLE001
            self.notify(f"Cannot open session: {exc}", severity="error")
            return
        self.state.store = store
        self.state.plan = plan
        self.state.options = plan.options
        self.state.source_spec = RepoSpec("source", plan.source_fs, plan.source_type, plan.source_fs)
        self.state.target_spec = RepoSpec("target", plan.target_fs, plan.target_type, plan.target_fs)
        self.push_screen(TransferScreen())


def run_tui(**kwargs) -> None:
    CloudHopApp(**kwargs).run()
