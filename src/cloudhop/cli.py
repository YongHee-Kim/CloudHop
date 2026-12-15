"""Typer CLI: ``cloudhop`` (TUI) plus scriptable subcommands."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from .config import load_config, load_rules
from .core.cleanup import build_cleanup_tree, execute_cleanup
from .core.comparator import build_plan
from .core.demo import create_demo_sandbox
from .core.pipeline import make_client, resolve_spec, scan_repository
from .core.reports import human_bytes, save_reports
from .core.session import SessionStore, list_sessions
from .core.transfer import TransferEngine, TransferProgress
from .models import DuplicatePolicy, PlanOptions
from .rclone.backend import RcloneRepo, RepoSpec
from .rclone.conventions import display_name
from .rclone.runner import find_rclone, install_hint, list_remotes, rclone_version, remote_config_issue

app = typer.Typer(
    add_completion=False,
    no_args_is_help=False,
    help="CloudHop — move everything between clouds safely (rclone-powered).",
)
console = Console()


def _run(coro):
    return asyncio.run(coro)


def _version_callback(value: bool) -> None:
    if value:
        from . import __version__

        console.print(f"cloudhop {__version__}")
        raise typer.Exit()


@app.callback(invoke_without_command=True)
def main_callback(
    ctx: typer.Context,
    version: bool = typer.Option(
        False, "--version", help="Show the CloudHop version and exit.", callback=_version_callback, is_eager=True
    ),
) -> None:
    """Launch the interactive 6-step wizard when no subcommand is given."""
    if ctx.invoked_subcommand is None:
        from .tui.app import run_tui

        run_tui()


@app.command()
def demo(
    directory: Optional[Path] = typer.Option(None, help="Where to create the sandbox (default ~/.cloudhop/demo_sandbox)"),
    no_tui: bool = typer.Option(False, "--no-tui", help="Only create the folders"),
) -> None:
    """Create the local Demo Sandbox (OneDrive_Demo -> GoogleDrive_Demo) and launch the wizard."""
    od, gd = create_demo_sandbox(directory)
    console.print(f"[green]Demo sandbox ready[/]\n  source: {od}\n  target: {gd}")
    if not no_tui:
        from .tui.app import run_tui

        run_tui(source=str(od), target=str(gd))


@app.command()
def doctor() -> None:
    """Check that rclone is installed and show configured clouds."""
    binary = find_rclone()
    if binary is None:
        console.print(f"[red]rclone not found.[/] Install it with:  [b]{install_hint()}[/]")
        console.print("Then connect clouds with [b]rclone config[/] or from CloudHop Step 1.")
        raise typer.Exit(1)
    console.print(f"[green]✓[/] {_run(rclone_version(binary))}  ({binary})")
    _print_remotes(binary)


@app.command()
def remotes() -> None:
    """List rclone remotes (clouds) CloudHop can use."""
    binary = find_rclone()
    if binary is None:
        console.print(f"[red]rclone not found.[/] Install it with:  [b]{install_hint()}[/]")
        raise typer.Exit(1)
    _print_remotes(binary)


def _print_remotes(binary: str) -> None:
    found = _run(list_remotes(binary))
    if not found:
        console.print("No clouds configured yet. Run [b]rclone config[/] or use '+ Connect New Cloud' in the TUI.")
        return
    table = Table(title="Configured clouds")
    table.add_column("Remote")
    table.add_column("Type")
    issues = {}
    for r in found:
        table.add_row(f"{r.name}:", f"{r.type} ({display_name(r.type)})")
        issue = _run(remote_config_issue(binary, r.name, r.type))
        if issue:
            issues[r.name] = issue
    console.print(table)
    for name, issue in issues.items():
        console.print(f"[yellow]⚠ {name}:[/] {issue}")


async def _prepare(source: str, target: str, options: PlanOptions, client):
    s_spec = await resolve_spec(source, "source")
    t_spec = await resolve_spec(target, "target")
    s_repo, t_repo = RcloneRepo(s_spec, client), RcloneRepo(t_spec, client)
    console.print(f"Scanning [b]{s_spec.name}[/] and [b]{t_spec.name}[/] …")
    s_scan, t_scan = await asyncio.gather(scan_repository(s_repo), scan_repository(t_repo))
    for res in (s_scan, t_scan):
        if res.error:
            raise typer.BadParameter(f"scan of {res.repo.spec.name} failed: {res.error}")
    plan = build_plan(
        s_scan.items, t_scan.items,
        source_fs=s_spec.fs, target_fs=t_spec.fs,
        source_type=s_spec.backend_type, target_type=t_spec.backend_type,
        options=options, rules=load_rules(), target_manifest=t_scan.manifest,
    )
    return s_repo, t_repo, plan


def _options(policy: str, unified: bool, by_date: bool, media_root: Optional[str], pattern: Optional[str]) -> PlanOptions:
    return PlanOptions(
        unified_layout=unified,
        organize_loose_media_by_date=by_date,
        duplicate_policy=DuplicatePolicy(policy),
        target_media_root=media_root,
        target_date_pattern=pattern,
    )


def _print_plan(plan) -> None:
    tp = plan.target_profile
    console.print(
        f"Plan [b]{plan.plan_id}[/]: {len(plan.copy_actions)} to copy ({human_bytes(plan.total_copy_bytes)}), "
        f"{len(plan.skip_actions)} exact duplicates skipped, {len(plan.clusters)} duplicate clusters flagged.\n"
        f"Target media root: {tp.media_root or '(selected folder)'} / {tp.date_pattern or '(flat)'} ({tp.detected_from})"
    )


POLICY_HELP = "skip_exact (default) or transfer_all"


@app.command()
def compare(
    source: str = typer.Option(..., "--source", "-s", help="rclone remote (onedrive:) or local folder"),
    target: str = typer.Option(..., "--target", "-t", help="rclone remote (gdrive:Backup) or local folder"),
    policy: str = typer.Option("skip_exact", help=POLICY_HELP),
    unified: bool = typer.Option(True, "--unified/--no-unified", help="Unified non-media layout"),
    by_date: bool = typer.Option(True, "--by-date/--no-by-date", help="Organize loose media by date"),
    media_root: Optional[str] = typer.Option(None, help="Override target media root"),
    date_pattern: Optional[str] = typer.Option(None, help="Override date pattern, e.g. {YYYY}/{MM}"),
    report_dir: Optional[Path] = typer.Option(None, help="Where to write reports"),
) -> None:
    """Dry run: scan both sides, build the plan and write Markdown + JSON reports. Nothing is copied."""

    async def go():
        async with make_client() as client:
            _, _, plan = await _prepare(source, target, _options(policy, unified, by_date, media_root, date_pattern), client)
        return plan

    plan = _run(go())
    _print_plan(plan)
    for name, path in save_reports(plan, report_dir).items():
        console.print(f"  {name}: {path}")


def _progress_printer():
    last = {"n": -1}

    def show(p: TransferProgress) -> None:
        done = p.done_copies
        if done != last["n"]:
            last["n"] = done
            console.print(
                f"  {done}/{p.total_copies} · verified {p.verified} · failed {p.failed} · "
                f"{human_bytes(p.bytes_done)} of {human_bytes(p.bytes_total)}",
                highlight=False,
            )

    return show


async def _cleanup(store: SessionStore, source: RcloneRepo, folders: list[str], trash: bool) -> None:
    result = await execute_cleanup(store, source, folders, use_trash=trash, granular=True)
    console.print(
        f"Cleanup: [green]{len(result.deleted)} removed[/], {len(result.protected)} protected, "
        f"{len(result.failed)} failed."
    )
    for note in result.notes:
        console.print(f"  {note}")


@app.command()
def migrate(
    source: str = typer.Option(..., "--source", "-s"),
    target: str = typer.Option(..., "--target", "-t"),
    policy: str = typer.Option("skip_exact", help=POLICY_HELP),
    unified: bool = typer.Option(True, "--unified/--no-unified"),
    by_date: bool = typer.Option(True, "--by-date/--no-by-date"),
    media_root: Optional[str] = typer.Option(None),
    date_pattern: Optional[str] = typer.Option(None),
    concurrency: Optional[int] = typer.Option(None, help="Parallel transfers (default from config, 8)"),
    cleanup_folder: list[str] = typer.Option([], "--cleanup-folder", help="Source folder to clean after verification"),
    permanent: bool = typer.Option(False, "--permanent", help="Delete permanently instead of Trash (dangerous)"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Do not ask for confirmation"),
) -> None:
    """Copy -> verify checksums -> reports -> optional verified-only folder cleanup."""

    async def go():
        async with make_client() as client:
            s_repo, t_repo, plan = await _prepare(
                source, target, _options(policy, unified, by_date, media_root, date_pattern), client
            )
            _print_plan(plan)
            if not yes and not typer.confirm("Start the transfer?"):
                raise typer.Exit(0)
            store = SessionStore.create(plan)
            console.print(f"Session: {store.path}")
            engine = TransferEngine(
                store, s_repo, t_repo,
                concurrency=concurrency or load_config().concurrency,
                on_progress=_progress_printer(), rules=load_rules(),
            )
            progress = await engine.run()
            console.print(f"[b]Done[/]: {progress.verified} verified, {progress.skipped} skipped, {progress.failed} failed")
            if cleanup_folder:
                if not yes and not typer.confirm(
                    f"{'PERMANENTLY delete' if permanent else 'Move to Trash'} verified files in {cleanup_folder}?"
                ):
                    console.print("Cleanup skipped.")
                else:
                    await _cleanup(store, s_repo, cleanup_folder, not permanent)
            return store

    store = _run(go())
    for name, path in save_reports(store.load_plan()).items():
        console.print(f"  {name}: {path}")


@app.command()
def sessions() -> None:
    """List saved (resumable) sessions."""
    found = list_sessions()
    if not found:
        console.print("No sessions yet.")
        return
    table = Table(title="CloudHop sessions")
    for col in ("Plan", "Source", "Destination", "State", "Verified", "Failed", "Remaining", "Updated"):
        table.add_column(col)
    for s in found:
        table.add_row(
            s.plan_id, s.source_fs, s.target_fs, s.state, str(s.counts.get("verified", 0)),
            str(s.counts.get("failed", 0)), str(s.remaining), s.updated_at[:19].replace("T", " "),
        )
    console.print(table)


@app.command()
def resume(
    plan_id: str = typer.Argument(..., help="Plan id from 'cloudhop sessions'"),
    retry_failed: bool = typer.Option(False, "--retry-failed", help="Also retry files that failed"),
    concurrency: Optional[int] = typer.Option(None, help="Parallel transfers (default from config, 8)"),
    tui: bool = typer.Option(False, "--tui", help="Resume inside the interactive wizard"),
) -> None:
    """Resume an interrupted migration. Verified files are never transferred again."""
    store = SessionStore.for_plan_id(plan_id)
    if not store.path.exists():
        console.print(f"[red]No session {plan_id}[/]")
        raise typer.Exit(1)
    if tui:
        from .tui.app import run_tui

        run_tui(resume_plan_id=plan_id)
        return
    header = store.header()

    async def go():
        async with make_client() as client:
            s = RcloneRepo(RepoSpec("source", header["source_fs"], header["source_type"]), client)
            t = RcloneRepo(RepoSpec("target", header["target_fs"], header["target_type"]), client)
            engine = TransferEngine(store, s, t, concurrency=concurrency or load_config().concurrency,
                                    on_progress=_progress_printer(), rules=load_rules())
            return await engine.run(retry_failed=retry_failed)

    progress = _run(go())
    console.print(f"[b]Done[/]: {progress.verified} verified, {progress.skipped} skipped, {progress.failed} failed")
    for name, path in save_reports(store.load_plan()).items():
        console.print(f"  {name}: {path}")


@app.command()
def cleanup(
    plan_id: str = typer.Argument(...),
    folder: list[str] = typer.Option([], "--folder", "-f", help="Source folder(s) to clean (repeatable)"),
    permanent: bool = typer.Option(False, "--permanent"),
    yes: bool = typer.Option(False, "--yes", "-y"),
) -> None:
    """Verified-only cleanup of source folders for a finished session (Trash by default)."""
    store = SessionStore.for_plan_id(plan_id)
    if not store.path.exists():
        console.print(f"[red]No session {plan_id}[/]")
        raise typer.Exit(1)
    nodes = build_cleanup_tree(store.get_actions(), granular=False)
    if not folder:
        table = Table(title="Top-level source folders")
        for col in ("Folder", "Removable", "Protected"):
            table.add_column(col)
        for n in nodes:
            table.add_row(n.label, str(n.deletable), str(n.protected))
        console.print(table)
        console.print("Pass --folder NAME to clean a folder.")
        return
    if not yes and not typer.confirm(f"{'PERMANENTLY delete' if permanent else 'Move to Trash'} verified files in {folder}?"):
        raise typer.Exit(0)
    header = store.header()

    async def go():
        async with make_client() as client:
            s = RcloneRepo(RepoSpec("source", header["source_fs"], header["source_type"]), client)
            await _cleanup(store, s, folder, not permanent)

    _run(go())


def main() -> None:
    app()


if __name__ == "__main__":  # pragma: no cover
    main()
