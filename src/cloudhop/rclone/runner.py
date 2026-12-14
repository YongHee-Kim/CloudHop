"""Locate and run the ``rclone`` binary (CLI subprocess helpers).

All invocations pass arguments as a list (never ``shell=True``) so spaces and
special characters in paths are always safe.
"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from ..config import home_dir, load_config

# Backend flags applied to every rclone invocation so listings and copies agree
# on Google Workspace export names (e.g. "Budget" -> "Budget.xlsx").
GLOBAL_BACKEND_FLAGS: list[str] = [
    "--drive-export-formats",
    "docx,xlsx,pptx,pdf",
    "--drive-use-trash",
]

_REMOTE_RE = re.compile(r"^([A-Za-z0-9_][A-Za-z0-9_.\- @]+):")


class RcloneError(RuntimeError):
    """An rclone command or rc call failed."""

    def __init__(self, message: str, *, returncode: int | None = None, stderr: str = "") -> None:
        super().__init__(message)
        self.returncode = returncode
        self.stderr = stderr


class RcloneNotFound(RcloneError):
    pass


@dataclass(frozen=True)
class RemoteInfo:
    name: str
    type: str

    @property
    def fs(self) -> str:
        return f"{self.name}:"


def _candidate_paths() -> list[Path]:
    exe = "rclone.exe" if os.name == "nt" else "rclone"
    candidates = [home_dir() / "bin" / exe]
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA")
        if local:
            # winget installs a shim here which is not always on PATH in
            # every shell (e.g. Git Bash, freshly opened IDE terminals).
            candidates.append(Path(local) / "Microsoft" / "WinGet" / "Links" / exe)
        for env in ("ProgramFiles", "ProgramFiles(x86)"):
            base = os.environ.get(env)
            if base:
                candidates.append(Path(base) / "rclone" / exe)
        candidates.append(Path(os.environ.get("USERPROFILE", "~")) / "scoop" / "shims" / exe)
    else:
        candidates += [Path("/opt/homebrew/bin/rclone"), Path("/usr/local/bin/rclone"), Path("/usr/bin/rclone")]
    return candidates


def find_rclone(explicit: str | None = None) -> str | None:
    """Return the path to a usable rclone binary, or None."""
    env = os.environ.get("CLOUDHOP_RCLONE")
    if env == "":  # explicit opt-out (used by tests)
        return None
    for value in (explicit, env, load_config().rclone_path):
        if value and Path(value).is_file():
            return str(Path(value))
    found = shutil.which("rclone")
    if found:
        return found
    for path in _candidate_paths():
        if path.is_file():
            return str(path)
    return None


def install_hint(platform: str | None = None) -> str:
    platform = platform or sys.platform
    if platform.startswith("win"):
        return "winget install Rclone.Rclone"
    if platform == "darwin":
        return "brew install rclone"
    return "curl https://rclone.org/install.sh | sudo bash"


def is_remote_spec(spec: str) -> bool:
    """True for ``name:path`` rclone remotes, False for local paths (incl. ``C:\\x``)."""
    if re.match(r"^[A-Za-z]:([\\/]|$)", spec):
        return False
    return bool(_REMOTE_RE.match(spec))


def remote_name(spec: str) -> str | None:
    m = _REMOTE_RE.match(spec)
    return m.group(1).split(",", 1)[0] if m and is_remote_spec(spec) else None


def parse_listremotes(output: str) -> list[RemoteInfo]:
    remotes: list[RemoteInfo] = []
    for line in output.splitlines():
        line = line.strip()
        if not line or ":" not in line:
            continue
        name, _, rest = line.partition(":")
        remotes.append(RemoteInfo(name=name.strip(), type=(rest.strip().split() or ["unknown"])[0]))
    return remotes


async def run_rclone(
    binary: str,
    args: list[str],
    *,
    input_bytes: bytes | None = None,
    timeout: float | None = None,
    check: bool = True,
) -> tuple[int, bytes, str]:
    """Run rclone asynchronously. Returns (returncode, stdout bytes, stderr text)."""
    proc = await asyncio.create_subprocess_exec(
        binary,
        *args,
        stdin=asyncio.subprocess.PIPE if input_bytes is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(input_bytes), timeout=timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        proc.kill()
        await proc.wait()
        raise
    err = stderr.decode("utf-8", errors="replace")
    if check and proc.returncode != 0:
        tail = err.strip().splitlines()[-3:] if err.strip() else []
        raise RcloneError(
            f"rclone {args[0] if args else ''} failed (exit {proc.returncode}): {' | '.join(tail)}",
            returncode=proc.returncode,
            stderr=err,
        )
    return proc.returncode or 0, stdout, err


async def rclone_version(binary: str) -> str:
    _, out, _ = await run_rclone(binary, ["version", "--check=false"], timeout=30)
    first = out.decode("utf-8", errors="replace").strip().splitlines()
    return first[0] if first else "rclone (unknown version)"


async def list_remotes(binary: str) -> list[RemoteInfo]:
    _, out, _ = await run_rclone(binary, ["listremotes", "--long"], timeout=30)
    return parse_listremotes(out.decode("utf-8", errors="replace"))


ONEDRIVE_DRIVE_ID_FIX = (
    "OneDrive sign-in succeeded but no drive was selected (rclone hit Microsoft's hidden 'b!…' drive: "
    "'ObjectHandle is Invalid'). Fix: run `rclone config`, choose e) Edit the remote, keep the existing "
    "token, and at 'Type of connection' pick 'Type in driveID' with your personal drive ID "
    "(the \"id\" from Microsoft Graph GET /me/drive), drive type 'personal'. See README › Troubleshooting."
)


async def remote_config_issue(binary: str, name: str, backend_type: str) -> str | None:
    """Detect remotes that exist but cannot work yet (e.g. OneDrive without drive_id)."""
    if backend_type != "onedrive":
        return None
    _, out, _ = await run_rclone(binary, ["config", "show", name], timeout=30, check=False)
    # Only option *names* are inspected; values (tokens) are never read or shown.
    keys = {
        line.split("=", 1)[0].strip()
        for line in out.decode("utf-8", errors="replace").splitlines()
        if "=" in line
    }
    if not {"drive_id", "drive_type"} <= keys:
        return ONEDRIVE_DRIVE_ID_FIX
    return None


def config_create_interactive(binary: str, name: str, backend_type: str) -> int:
    """Run ``rclone config create`` attached to the user's terminal.

    rclone opens the browser for its built-in OAuth app; the user only clicks
    "Sign in". Call this while the TUI is suspended (``with app.suspend():``).
    """
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.\-]*", name):
        raise ValueError("Remote names may only contain letters, digits, '_', '-' and '.'")
    args = [binary, "config", "create", name, backend_type]
    if backend_type == "drive":
        args += ["scope=drive"]
    return subprocess.call(args)


def config_interactive(binary: str) -> int:
    """Run the full interactive ``rclone config`` menu (for 'Other Cloud')."""
    return subprocess.call([binary, "config"])
