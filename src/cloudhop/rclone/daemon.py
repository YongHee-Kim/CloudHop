"""Lifecycle manager for a private ``rclone rcd`` (Remote Control Daemon).

One daemon is started per CloudHop session on 127.0.0.1 with a random port and
random credentials. All runtime operations (list, stat, copyfile, deletefile,
hashsum, stats) then go over local HTTP: no per-file process spawn, shared OAuth
token cache and a shared keep-alive connection pool.
"""

from __future__ import annotations

import asyncio
import secrets
import socket
from typing import Any

import httpx

from .runner import GLOBAL_BACKEND_FLAGS, RcloneError


# Performance flags applied to `rclone rcd`: larger upload chunks for Google Drive
# and OneDrive (50M is an exact multiple of OneDrive's 320KiB requirement), larger
# stream buffer, and higher checker parallelism for listings.
DAEMON_PERF_FLAGS: list[str] = [
    "--buffer-size",
    "32M",
    "--checkers",
    "16",
    "--drive-chunk-size",
    "64M",
    "--onedrive-chunk-size",
    "50M",
]


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class RcloneDaemon:
    def __init__(self, binary: str, *, extra_args: list[str] | None = None) -> None:
        self.binary = binary
        self.extra_args = list(extra_args or [])
        self.user = "cloudhop"
        self.password = secrets.token_urlsafe(24)
        self.port: int | None = None
        self._proc: asyncio.subprocess.Process | None = None
        self._http: httpx.AsyncClient | None = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/"

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    async def start(self, *, timeout: float = 20.0) -> None:
        if self.running:
            return
        self.port = free_port()
        args = [
            "rcd",
            "--rc-addr",
            f"127.0.0.1:{self.port}",
            "--rc-user",
            self.user,
            "--rc-pass",
            self.password,
            "--retries",
            "3",
            "--low-level-retries",
            "10",
            *DAEMON_PERF_FLAGS,
            *GLOBAL_BACKEND_FLAGS,
            *self.extra_args,
        ]
        self._proc = await asyncio.create_subprocess_exec(
            self.binary,
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        self._http = httpx.AsyncClient(
            base_url=self.url,
            auth=(self.user, self.password),
            timeout=httpx.Timeout(None, connect=5.0),
            limits=httpx.Limits(max_connections=100, max_keepalive_connections=64),
        )
        deadline = asyncio.get_running_loop().time() + timeout
        last_error: Exception | None = None
        while asyncio.get_running_loop().time() < deadline:
            if self._proc.returncode is not None:
                raise RcloneError(f"rclone rcd exited early with code {self._proc.returncode}")
            try:
                await self.call("rc/noop", {})
                return
            except (httpx.HTTPError, RcloneError) as exc:
                last_error = exc
                await asyncio.sleep(0.15)
        await self.stop()
        raise RcloneError(f"rclone rcd did not become ready: {last_error}")

    async def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if self._http is None:
            raise RcloneError("rclone daemon is not started")
        response = await self._http.post(method, json=params or {})
        try:
            data = response.json()
        except ValueError:
            data = {"error": response.text}
        if response.status_code != 200:
            raise RcloneError(
                f"rc {method} failed ({response.status_code}): {data.get('error', 'unknown error')}",
                returncode=response.status_code,
            )
        return data if isinstance(data, dict) else {"result": data}

    async def stop(self) -> None:
        proc, http = self._proc, self._http
        self._proc = self._http = None
        if http is not None:
            if proc is not None and proc.returncode is None:
                try:
                    await asyncio.wait_for(http.post("core/quit", json={}), timeout=3)
                except (httpx.HTTPError, asyncio.TimeoutError, OSError):
                    pass
            # Close keep-alive sockets *before* rclone exits, otherwise Windows' proactor
            # logs a harmless "ConnectionResetError: [WinError 10054]" at shutdown.
            await http.aclose()
        if proc is not None and proc.returncode is None:
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()

    async def __aenter__(self) -> "RcloneDaemon":
        await self.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.stop()
