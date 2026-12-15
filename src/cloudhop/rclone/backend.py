"""High-level repository adapter on top of rclone.

Layers:

* ``RcloneClient`` – the transport contract (``lsjson``, ``stat``, ``copyfile``...).
  - ``CliRcloneClient``    – one rclone subprocess per call.
  - ``DaemonRcloneClient`` – ``rclone rcd`` over local HTTP (default for runtime).
  - ``LocalPythonClient``  – pure-Python stand-in for local folders, used by tests
    and by the demo sandbox when rclone is not installed yet.
* ``RcloneRepo`` – one Source/Destination repository (an rclone fs string plus
  backend type) exposing CloudHop-level operations that return ``CloudItem``s.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import mimetypes
import os
import posixpath
import re
import shutil
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..models import CloudItem, FileHashes
from .conventions import ProviderConventions, conventions_for
from .daemon import RcloneDaemon
from .runner import GLOBAL_BACKEND_FLAGS, RcloneError, is_remote_spec, run_rclone

CLOUDHOP_DIR = ".cloudhop"
LAYOUT_MANIFEST = f"{CLOUDHOP_DIR}/layout.json"
LOCAL_TRASH_DIR = f"{CLOUDHOP_DIR}/trash"


# --------------------------------------------------------------------------- helpers


def join_fs(fs: str, rel: str) -> str:
    """Join an rclone fs string (``remote:``, ``remote:sub`` or local path) with a relative path."""
    rel = rel.strip("/")
    if not rel:
        return fs
    if fs.endswith((":", "/", "\\")):
        return f"{fs}{rel}"
    return f"{fs}/{rel}"


def fs_with_options(fs: str, options: dict[str, str]) -> str:
    """Add backend options to a remote via rclone connection-string syntax.

    ``gdrive:Photos`` + ``{"use_trash": "false"}`` -> ``gdrive,use_trash=false:Photos``.
    Local paths are returned unchanged.
    """
    if not options or not is_remote_spec(fs):
        return fs
    name, _, rest = fs.partition(":")
    opts = ",".join(f"{k}={v}" for k, v in options.items())
    return f"{name},{opts}:{rest}"


def parse_rclone_time(value: str | None) -> datetime | None:
    if not value:
        return None
    text = value.strip()
    # Trim nanoseconds to microseconds for datetime.fromisoformat.
    text = re.sub(r"(\.\d{6})\d+", r"\1", text)
    text = text.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def item_from_lsjson(entry: dict[str, Any], *, prefix: str = "", repo: str = "source") -> CloudItem:
    path = entry.get("Path") or entry.get("Name") or ""
    if prefix:
        path = posixpath.join(prefix, path)
    size = entry.get("Size")
    return CloudItem(
        item_id=str(entry.get("ID") or path),
        path=path,
        size=int(size) if size is not None else -1,
        mime_type=str(entry.get("MimeType") or ""),
        mod_time=parse_rclone_time(entry.get("ModTime")),
        hashes=FileHashes.from_mapping(entry.get("Hashes")),
        metadata=dict(entry.get("Metadata") or {}),
        repo=repo,
    )


def is_missing_dir_error(exc: RcloneError) -> bool:
    text = f"{exc} {exc.stderr}".lower()
    return "directory not found" in text or "dir not found" in text


def _excluded(path: str) -> bool:
    return path == CLOUDHOP_DIR or path.startswith(CLOUDHOP_DIR + "/")


# --------------------------------------------------------------------------- client contract


class RcloneClient(ABC):
    """Transport contract. ``fs`` is any rclone fs string; ``remote`` is a relative path."""

    kind: str = "abstract"

    async def start(self) -> None:  # pragma: no cover - default no-op
        return None

    async def close(self) -> None:  # pragma: no cover - default no-op
        return None

    @abstractmethod
    async def lsjson(self, fs: str, *, recursive: bool = True, hashes: bool = True) -> list[dict[str, Any]]: ...

    @abstractmethod
    async def stat(self, fs: str, remote: str, *, hashes: bool = True) -> dict[str, Any] | None: ...

    async def list_dirs(self, fs: str) -> list[str]:
        """Top-level folder names of ``fs`` (used for helpful 'not found' messages)."""
        return []

    @abstractmethod
    async def about(self, fs: str) -> dict[str, Any]: ...

    @abstractmethod
    async def copyfile(
        self,
        src_fs: str,
        src_remote: str,
        dst_fs: str,
        dst_remote: str,
        *,
        ignore_existing: bool = False,
    ) -> None: ...

    @abstractmethod
    async def movefile(self, src_fs: str, src_remote: str, dst_fs: str, dst_remote: str) -> None: ...

    @abstractmethod
    async def deletefile(self, fs: str, remote: str) -> None: ...

    @abstractmethod
    async def cat(self, fs: str, remote: str) -> bytes: ...

    @abstractmethod
    async def rcat(self, fs: str, remote: str, data: bytes) -> None: ...

    @abstractmethod
    async def hashsum(self, fs: str, remote: str, algorithm: str, *, download: bool = True) -> str | None: ...

    async def stats(self) -> dict[str, Any]:
        return {}

    async def __aenter__(self) -> "RcloneClient":
        await self.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()


def _parse_hashsum(output: str) -> str | None:
    for line in output.splitlines():
        line = line.strip()
        if line:
            value = line.split()[0].lower()
            return None if value in ("unsupported", "") else value
    return None


class CliRcloneClient(RcloneClient):
    kind = "cli"

    def __init__(self, binary: str, *, extra_args: list[str] | None = None) -> None:
        self.binary = binary
        self.extra_args = list(extra_args or [])

    def _args(self, *args: str) -> list[str]:
        return [*args, *GLOBAL_BACKEND_FLAGS, *self.extra_args]

    async def _run(self, *args: str, input_bytes: bytes | None = None, timeout: float | None = None) -> bytes:
        _, out, _ = await run_rclone(self.binary, self._args(*args), input_bytes=input_bytes, timeout=timeout)
        return out

    async def lsjson(self, fs: str, *, recursive: bool = True, hashes: bool = True) -> list[dict[str, Any]]:
        args = ["lsjson", "--files-only", "--metadata"]
        if recursive:
            args.extend(["--recursive", "--fast-list"])
        if hashes:
            args.append("--hash")
        out = await self._run(*args, fs)
        data = json.loads(out.decode("utf-8") or "[]")
        return data if isinstance(data, list) else []

    async def list_dirs(self, fs: str) -> list[str]:
        out = await self._run("lsf", "--dirs-only", fs, timeout=120)
        return [line.rstrip("/") for line in out.decode("utf-8", errors="replace").splitlines() if line.strip()]

    async def stat(self, fs: str, remote: str, *, hashes: bool = True) -> dict[str, Any] | None:
        args = ["lsjson", "--stat"] + (["--hash"] if hashes else []) + [join_fs(fs, remote)]
        try:
            out = await self._run(*args)
        except RcloneError as exc:
            if exc.returncode == 3 or "not found" in exc.stderr.lower():
                return None
            raise
        data = json.loads(out.decode("utf-8") or "null")
        if isinstance(data, dict):
            data["Path"] = remote
        return data or None

    async def about(self, fs: str) -> dict[str, Any]:
        out = await self._run("about", "--json", fs, timeout=60)
        return json.loads(out.decode("utf-8") or "{}")

    async def copyfile(
        self,
        src_fs: str,
        src_remote: str,
        dst_fs: str,
        dst_remote: str,
        *,
        ignore_existing: bool = False,
    ) -> None:
        args = [
            "copyto",
            join_fs(src_fs, src_remote),
            join_fs(dst_fs, dst_remote),
            "--retries",
            "3",
            "--use-json-log",
            "--stats-one-line",
            "--stats",
            "1s",
        ]
        if ignore_existing:
            args.append("--ignore-existing")
        await self._run(*args)

    async def movefile(self, src_fs: str, src_remote: str, dst_fs: str, dst_remote: str) -> None:
        await self._run("moveto", join_fs(src_fs, src_remote), join_fs(dst_fs, dst_remote))

    async def deletefile(self, fs: str, remote: str) -> None:
        await self._run("deletefile", join_fs(fs, remote))

    async def cat(self, fs: str, remote: str) -> bytes:
        return await self._run("cat", join_fs(fs, remote), timeout=120)

    async def rcat(self, fs: str, remote: str, data: bytes) -> None:
        await self._run("rcat", join_fs(fs, remote), input_bytes=data, timeout=120)

    async def hashsum(self, fs: str, remote: str, algorithm: str, *, download: bool = True) -> str | None:
        args = ["hashsum", algorithm, join_fs(fs, remote)]
        if download:
            args.append("--download")
        out = await self._run(*args)
        return _parse_hashsum(out.decode("utf-8", errors="replace"))


class DaemonRcloneClient(RcloneClient):
    """Runtime client over ``rclone rcd``; small cat/rcat calls use the CLI."""

    kind = "daemon"

    def __init__(self, binary: str, daemon: RcloneDaemon | None = None) -> None:
        self.binary = binary
        self.daemon = daemon or RcloneDaemon(binary)
        self.cli = CliRcloneClient(binary)

    async def start(self) -> None:
        await self.daemon.start()

    async def close(self) -> None:
        await self.daemon.stop()

    async def lsjson(self, fs: str, *, recursive: bool = True, hashes: bool = True) -> list[dict[str, Any]]:
        opt = {
            "recurse": recursive,
            "fastList": recursive,
            "filesOnly": True,
            "showHash": hashes,
            "metadata": True,
        }
        data = await self.daemon.call("operations/list", {"fs": fs, "remote": "", "opt": opt})
        return list(data.get("list") or [])

    async def list_dirs(self, fs: str) -> list[str]:
        data = await self.daemon.call("operations/list", {"fs": fs, "remote": "", "opt": {"dirsOnly": True}})
        return [e.get("Name") or e.get("Path") for e in data.get("list") or []]

    async def stat(self, fs: str, remote: str, *, hashes: bool = True) -> dict[str, Any] | None:
        try:
            data = await self.daemon.call(
                "operations/stat", {"fs": fs, "remote": remote, "opt": {"showHash": hashes}}
            )
        except RcloneError as exc:
            if exc.returncode == 404:
                return None
            raise
        return data.get("item")

    async def about(self, fs: str) -> dict[str, Any]:
        return await self.daemon.call("operations/about", {"fs": fs})

    async def copyfile(
        self,
        src_fs: str,
        src_remote: str,
        dst_fs: str,
        dst_remote: str,
        *,
        ignore_existing: bool = False,
    ) -> None:
        params: dict[str, Any] = {
            "srcFs": src_fs,
            "srcRemote": src_remote,
            "dstFs": dst_fs,
            "dstRemote": dst_remote,
        }
        if ignore_existing:
            params["_config"] = {"IgnoreExisting": True}
        await self.daemon.call("operations/copyfile", params)

    async def movefile(self, src_fs: str, src_remote: str, dst_fs: str, dst_remote: str) -> None:
        await self.daemon.call(
            "operations/movefile",
            {"srcFs": src_fs, "srcRemote": src_remote, "dstFs": dst_fs, "dstRemote": dst_remote},
        )

    async def deletefile(self, fs: str, remote: str) -> None:
        await self.daemon.call("operations/deletefile", {"fs": fs, "remote": remote})

    async def cat(self, fs: str, remote: str) -> bytes:
        return await self.cli.cat(fs, remote)

    async def rcat(self, fs: str, remote: str, data: bytes) -> None:
        await self.cli.rcat(fs, remote, data)

    async def hashsum(self, fs: str, remote: str, algorithm: str, *, download: bool = True) -> str | None:
        data = await self.daemon.call(
            "operations/hashsum",
            {"fs": join_fs(fs, remote), "hashType": algorithm, "download": download},
        )
        return _parse_hashsum("\n".join(data.get("hashsum") or []))

    async def stats(self) -> dict[str, Any]:
        try:
            return await self.daemon.call("core/stats", {})
        except Exception:  # noqa: BLE001 - stats are best-effort
            return {}


# --------------------------------------------------------------------------- pure-Python local client


def _quickxor(data: bytes) -> str:
    """Microsoft QuickXorHash (hex), matching rclone's ``quickxor`` output."""
    width, shift = 160, 11
    cells = [0] * 3  # 160 bits stored in 3 x 64-bit cells (last uses 32 bits)
    bit = 0
    for byte in data:
        idx, offset = bit // 64, bit % 64
        cell_bits = 32 if idx == 2 else 64
        if offset <= cell_bits - 8:
            cells[idx] ^= byte << offset
        else:
            low = cell_bits - offset
            cells[idx] ^= (byte << offset) & ((1 << cell_bits) - 1)
            nxt = 0 if idx == 2 else idx + 1
            cells[nxt] ^= byte >> low
        bit = (bit + shift) % width
    raw = bytearray()
    for i, cell in enumerate(cells):
        nbytes = 4 if i == 2 else 8
        raw += (cell & ((1 << (nbytes * 8)) - 1)).to_bytes(nbytes, "little")
    length = len(data).to_bytes(8, "little")
    for i in range(8):
        raw[width // 8 - 8 + i] ^= length[i]
    return raw.hex()


def _file_hashes(path: Path) -> dict[str, str]:
    sha256, md5, sha1 = hashlib.sha256(), hashlib.md5(), hashlib.sha1()
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            sha256.update(chunk)
            md5.update(chunk)
            sha1.update(chunk)
    return {"sha256": sha256.hexdigest(), "md5": md5.hexdigest(), "sha1": sha1.hexdigest()}


def _safe_rel(rel: str) -> str:
    parts = [p for p in rel.replace("\\", "/").split("/") if p not in ("", ".")]
    for part in parts:
        if part == ".." or ":" in part:
            raise RcloneError(f"unsafe relative path: {rel!r}")
    return "/".join(parts)


class LocalPythonClient(RcloneClient):
    """Pure-Python implementation of the client contract for local folders.

    Not a replacement for rclone; it exists so the test-suite and the demo
    sandbox work on machines where rclone has not been installed yet.
    """

    kind = "local-python"

    def __init__(self, hash_types_by_fs: dict[str, tuple[str, ...]] | None = None) -> None:
        self.copies = 0
        # Optional per-fs restriction of reported hash types, to emulate e.g.
        # OneDrive (quickxor only) vs Google Drive (md5 only) in tests.
        self.hash_types_by_fs = dict(hash_types_by_fs or {})

    def _hash_types(self, root: Path) -> tuple[str, ...] | None:
        for fs, types in self.hash_types_by_fs.items():
            if Path(fs) == root:
                return types
        return None

    @staticmethod
    def _root(fs: str) -> Path:
        if is_remote_spec(fs):
            raise RcloneError(f"rclone is required for cloud remotes ({fs}); see 'cloudhop doctor'")
        return Path(fs)

    def _path(self, fs: str, remote: str) -> Path:
        rel = _safe_rel(remote)
        # normpath instead of resolve(): avoids races with concurrent mkdir on Windows.
        return Path(os.path.normpath(os.path.join(self._root(fs), rel))) if rel else self._root(fs)

    def _entry(self, root: Path, path: Path, rel: str, hashes: bool) -> dict[str, Any]:
        st = path.stat()
        entry: dict[str, Any] = {
            "Path": rel,
            "Name": path.name,
            "Size": st.st_size,
            "MimeType": mimetypes.guess_type(path.name)[0] or "application/octet-stream",
            "ModTime": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(),
            "IsDir": False,
        }
        if hashes:
            allowed = self._hash_types(root)
            values = _file_hashes(path)
            if allowed is not None:
                if "quickxor" in allowed:
                    values["quickxor"] = _quickxor(path.read_bytes())
                values = {k: v for k, v in values.items() if k in allowed}
            entry["Hashes"] = values
        return entry

    async def lsjson(self, fs: str, *, recursive: bool = True, hashes: bool = True) -> list[dict[str, Any]]:
        root = self._root(fs)

        def walk() -> list[dict[str, Any]]:
            out: list[dict[str, Any]] = []
            if not root.exists():
                raise RcloneError(f"directory not found: {root}", returncode=3)
            iterator = root.rglob("*") if recursive else root.glob("*")
            for path in sorted(iterator):
                if path.is_file():
                    rel = path.relative_to(root).as_posix()
                    out.append(self._entry(root, path, rel, hashes))
            return out

        return await asyncio.to_thread(walk)

    async def stat(self, fs: str, remote: str, *, hashes: bool = True) -> dict[str, Any] | None:
        path = self._path(fs, remote)
        if not path.is_file():
            return None
        return await asyncio.to_thread(self._entry, self._root(fs), path, _safe_rel(remote), hashes)

    async def list_dirs(self, fs: str) -> list[str]:
        root = self._root(fs)
        return sorted(p.name for p in root.iterdir() if p.is_dir()) if root.is_dir() else []

    async def about(self, fs: str) -> dict[str, Any]:
        root = self._root(fs)
        probe = root if root.exists() else root.parent
        usage = shutil.disk_usage(probe)
        return {"total": usage.total, "used": usage.used, "free": usage.free}

    async def copyfile(
        self,
        src_fs: str,
        src_remote: str,
        dst_fs: str,
        dst_remote: str,
        *,
        ignore_existing: bool = False,
    ) -> None:
        src, dst = self._path(src_fs, src_remote), self._path(dst_fs, dst_remote)
        if not src.is_file():
            raise RcloneError(f"object not found: {src_remote}", returncode=404)
        if ignore_existing and dst.exists():
            return

        def do() -> None:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)

        await asyncio.to_thread(do)
        self.copies += 1

    async def movefile(self, src_fs: str, src_remote: str, dst_fs: str, dst_remote: str) -> None:
        src, dst = self._path(src_fs, src_remote), self._path(dst_fs, dst_remote)
        if not src.is_file():
            raise RcloneError(f"object not found: {src_remote}", returncode=404)

        def do() -> None:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dst))

        await asyncio.to_thread(do)

    async def deletefile(self, fs: str, remote: str) -> None:
        path = self._path(fs, remote)
        if not path.is_file():
            raise RcloneError(f"object not found: {remote}", returncode=404)
        await asyncio.to_thread(path.unlink)

    async def cat(self, fs: str, remote: str) -> bytes:
        path = self._path(fs, remote)
        if not path.is_file():
            raise RcloneError(f"object not found: {remote}", returncode=404)
        return await asyncio.to_thread(path.read_bytes)

    async def rcat(self, fs: str, remote: str, data: bytes) -> None:
        path = self._path(fs, remote)

        def do() -> None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)

        await asyncio.to_thread(do)

    async def hashsum(self, fs: str, remote: str, algorithm: str, *, download: bool = True) -> str | None:
        path = self._path(fs, remote)
        if algorithm == "quickxor":
            return await asyncio.to_thread(lambda: _quickxor(path.read_bytes()))
        hashes = await asyncio.to_thread(_file_hashes, path)
        return hashes.get(algorithm)


# --------------------------------------------------------------------------- repository adapter


@dataclass
class RepoSpec:
    label: str  # "source" | "target"
    fs: str  # rclone fs string: "onedrive:", "gdrive:Photos", "C:/Users/me/OneDrive_Demo"
    backend_type: str = "local"
    display: str = ""

    @property
    def name(self) -> str:
        return self.display or self.fs


class RcloneRepo:
    def __init__(self, spec: RepoSpec, client: RcloneClient) -> None:
        self.spec = spec
        self.client = client
        sig = inspect.signature(client.copyfile)
        self._supports_ignore_existing = (
            "ignore_existing" in sig.parameters
            or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        )

    @property
    def fs(self) -> str:
        return self.spec.fs

    @property
    def backend_type(self) -> str:
        return self.spec.backend_type

    @property
    def conventions(self) -> ProviderConventions:
        return conventions_for(self.spec.backend_type)

    async def list_items(self, *, allow_missing: bool = False) -> list[CloudItem]:
        """List every file. With ``allow_missing`` a non-existent folder is an empty repo
        (a new destination folder is created by rclone on the first copy)."""
        try:
            entries = await self.client.lsjson(self.fs, recursive=True, hashes=True)
        except RcloneError as exc:
            if allow_missing and is_missing_dir_error(exc):
                return []
            raise
        items: list[CloudItem] = []
        for entry in entries:
            if entry.get("IsDir"):
                continue
            item = item_from_lsjson(entry, repo=self.spec.label)
            if not _excluded(item.path):
                items.append(item)
        return items

    async def about(self) -> dict[str, Any]:
        return await self.client.about(self.fs)

    def parent_fs(self) -> str | None:
        """``onedrive:사진/2024`` -> ``onedrive:사진``; ``onedrive:Pictures`` -> ``onedrive:``."""
        fs = self.fs.rstrip("/\\")
        if is_remote_spec(fs):
            name, _, rest = fs.partition(":")
            if not rest.strip("/"):
                return None
            parent = posixpath.dirname(rest.strip("/"))
            return f"{name}:{parent}"
        parent = os.path.dirname(fs)
        return parent if parent and parent != fs else None

    async def missing_folder_hint(self) -> str:
        parent = self.parent_fs()
        if parent is None:
            return ""
        try:
            names = await self.client.list_dirs(parent)
        except Exception:  # noqa: BLE001 - only a hint
            return ""
        if not names:
            return ""
        shown = ", ".join(sorted(names, key=str.lower)[:40])
        return f" Folders that exist in {parent}: {shown}"

    async def stat_item(self, path: str) -> CloudItem | None:
        entry = await self.client.stat(self.fs, path, hashes=True)
        if not entry:
            return None
        entry = dict(entry)
        entry["Path"] = path
        return item_from_lsjson(entry, repo=self.spec.label)

    async def copy_to(
        self,
        src_path: str,
        dest: "RcloneRepo",
        dst_path: str,
        *,
        ignore_existing: bool = False,
    ) -> None:
        if ignore_existing and self._supports_ignore_existing:
            await self.client.copyfile(self.fs, src_path, dest.fs, dst_path, ignore_existing=True)
        else:
            await self.client.copyfile(self.fs, src_path, dest.fs, dst_path)

    async def read_bytes(self, path: str) -> bytes:
        return await self.client.cat(self.fs, path)

    async def write_bytes(self, path: str, data: bytes) -> None:
        await self.client.rcat(self.fs, path, data)

    async def hashsum(self, path: str, algorithm: str, *, download: bool = True) -> str | None:
        return await self.client.hashsum(self.fs, path, algorithm, download=download)

    async def read_layout_manifest(self) -> dict[str, Any] | None:
        try:
            if await self.client.stat(self.fs, LAYOUT_MANIFEST, hashes=False) is None:
                return None
            data = json.loads((await self.read_bytes(LAYOUT_MANIFEST)).decode("utf-8"))
        except (RcloneError, ValueError, UnicodeDecodeError):
            return None
        return data if isinstance(data, dict) else None

    async def delete_file(self, path: str, *, use_trash: bool = True, trash_tag: str = "cleanup") -> str:
        """Delete one file, Trash/Recycle Bin first. Returns a short description of what happened."""
        btype = self.backend_type
        if btype == "local":
            if use_trash:
                trash_path = posixpath.join(LOCAL_TRASH_DIR, trash_tag, path)
                await self.client.movefile(self.fs, path, self.fs, trash_path)
                return f"moved to {trash_path}"
            await self.client.deletefile(self.fs, path)
            return "deleted permanently"
        if btype == "drive":
            fs = fs_with_options(self.fs, {"use_trash": "true" if use_trash else "false"})
        elif btype == "onedrive":
            fs = self.fs if use_trash else fs_with_options(self.fs, {"hard_delete": "true"})
        else:
            fs = self.fs
        await self.client.deletefile(fs, path)
        if use_trash and self.conventions.supports_trash:
            return "moved to Trash / Recycle Bin"
        return "deleted" if use_trash else "deleted permanently"
