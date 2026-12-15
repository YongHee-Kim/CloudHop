from __future__ import annotations

import json

import httpx
import pytest

from cloudhop.models import FileHashes
from cloudhop.rclone import backend as backend_mod
from cloudhop.rclone.backend import (
    CliRcloneClient,
    DaemonRcloneClient,
    LocalPythonClient,
    RcloneRepo,
    RepoSpec,
    _quickxor,
    fs_with_options,
    item_from_lsjson,
    join_fs,
    parse_rclone_time,
)
from cloudhop.rclone.daemon import RcloneDaemon
from cloudhop.rclone.runner import RcloneError, find_rclone, is_remote_spec, parse_listremotes, remote_name

# --------------------------------------------------------------------------- pure helpers


def test_parse_listremotes_long():
    out = "onedrive:    onedrive\ngdrive:      drive\nmy box:      box\n\n"
    remotes = parse_listremotes(out)
    assert [(r.name, r.type) for r in remotes] == [("onedrive", "onedrive"), ("gdrive", "drive"), ("my box", "box")]
    assert remotes[0].fs == "onedrive:"


@pytest.mark.parametrize(
    "spec,expected",
    [("onedrive:", True), ("gdrive:Photos/2024", True), ("C:\\Users\\me", False), ("C:/x", False),
     ("/home/me/x", False), ("relative/path", False), ("D:", False)],
)
def test_is_remote_spec(spec, expected):
    assert is_remote_spec(spec) is expected


def test_remote_name_and_join_fs():
    assert remote_name("gdrive:Photos") == "gdrive"
    assert remote_name("C:\\x") is None
    assert join_fs("onedrive:", "Pictures/a b.jpg") == "onedrive:Pictures/a b.jpg"
    assert join_fs("gdrive:Backup", "x.jpg") == "gdrive:Backup/x.jpg"
    assert join_fs("C:\\data\\", "x.jpg") == "C:\\data\\x.jpg"
    assert join_fs("gdrive:", "") == "gdrive:"


def test_fs_with_options_connection_string():
    assert fs_with_options("gdrive:Photos", {"use_trash": "false"}) == "gdrive,use_trash=false:Photos"
    assert fs_with_options("C:/local", {"use_trash": "false"}) == "C:/local"


def test_parse_rclone_time_nanoseconds():
    dt = parse_rclone_time("2024-05-12T10:15:00.123456789Z")
    assert dt.year == 2024 and dt.microsecond == 123456 and dt.utcoffset().total_seconds() == 0
    assert parse_rclone_time("2026-12-14T20:22:03.7276332+09:00").hour == 20
    assert parse_rclone_time("garbage") is None


def test_item_from_lsjson_google_doc_and_hashes():
    entry = {
        "Path": "Docs/Budget.xlsx", "Name": "Budget.xlsx", "Size": -1,
        "MimeType": "application/vnd.google-apps.spreadsheet", "ModTime": "2024-01-01T00:00:00Z",
        "ID": "1abcDEF", "Hashes": {"MD5": None, "sha256": "ABC"},
    }
    item = item_from_lsjson(entry, repo="target")
    assert item.item_id == "1abcDEF" and item.repo == "target"
    assert item.is_google_doc
    assert item.hashes.sha256 == "abc"


def test_quickxor_matches_rclone_reference():
    # Reference values produced by `rclone hashsum quickxor`.
    assert _quickxor(b"hello") == "6828031bd8f00600000000000500000000000000"
    assert _quickxor(b"x" * 1000) == "452f7ad18b5ef4a217bde845c779d1f39ef7bce7"


def test_file_hashes_match_rules():
    a = FileHashes(sha256="aa", md5="m1")
    b = FileHashes(sha256="aa", md5="m2")  # strongest shared algorithm wins
    assert a.match(b).value == "sha256"
    c = FileHashes(sha256="bb", md5="m1")
    assert a.match(c) is None  # sha256 disagrees -> different files
    assert FileHashes(quickxor="q").match(FileHashes(md5="m")) is None
    assert FileHashes(quickxor="q").common_algorithms(FileHashes(md5="m")) == []


def test_find_rclone_opt_out(monkeypatch):
    monkeypatch.setenv("CLOUDHOP_RCLONE", "")
    assert find_rclone() is None


# --------------------------------------------------------------------------- CLI client (mocked subprocess)


async def test_cli_client_builds_safe_argument_lists(monkeypatch):
    calls = []

    async def fake_run(binary, args, *, input_bytes=None, timeout=None, check=True):
        calls.append((binary, args, input_bytes))
        if args[0] == "lsjson" and "--stat" in args:
            return 0, json.dumps({"Path": "x", "Name": "x", "Size": 1, "Hashes": {"md5": "M"}}).encode(), ""
        if args[0] == "lsjson":
            return 0, b'[{"Path":"a b/c.jpg","Name":"c.jpg","Size":3,"Hashes":{"md5":"AA"}}]', ""
        if args[0] == "hashsum":
            return 0, b"deadbeef  c.jpg\n", ""
        return 0, b"", ""

    monkeypatch.setattr(backend_mod, "run_rclone", fake_run)
    client = CliRcloneClient("rclone")
    entries = await client.lsjson("onedrive:Pictures")
    assert entries[0]["Path"] == "a b/c.jpg"
    await client.copyfile("onedrive:", "a b/c.jpg", "gdrive:", "Google Photos/c.jpg")
    await client.rcat("gdrive:", ".cloudhop/layout.json", b"{}")
    assert await client.hashsum("onedrive:", "a b/c.jpg", "md5") == "deadbeef"
    stat = await client.stat("gdrive:", "x")
    assert stat["Path"] == "x"

    ls_args = calls[0][1]
    assert ls_args[:1] == ["lsjson"] and "--hash" in ls_args and "--recursive" in ls_args
    assert "onedrive:Pictures" in ls_args and "--drive-export-formats" in ls_args
    copy_args = calls[1][1]
    assert copy_args[:3] == ["copyto", "onedrive:a b/c.jpg", "gdrive:Google Photos/c.jpg"]
    assert calls[2][2] == b"{}"
    assert "--download" in calls[3][1]


# --------------------------------------------------------------------------- daemon client (mocked HTTP)


async def test_daemon_client_over_mock_transport():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        seen.append((request.url.path, body))
        path = request.url.path
        if path == "/operations/list":
            return httpx.Response(200, json={"list": [{"Path": "a.jpg", "Name": "a.jpg", "Size": 5}]})
        if path == "/operations/stat":
            if body["remote"] == "missing.jpg":
                return httpx.Response(200, json={"item": None})
            return httpx.Response(200, json={"item": {"Path": body["remote"], "Size": 5, "Hashes": {"md5": "x"}}})
        if path == "/operations/copyfile" and body["srcRemote"] == "boom":
            return httpx.Response(500, json={"error": "quota exceeded", "status": 500})
        if path == "/operations/hashsum":
            return httpx.Response(200, json={"hashType": "md5", "hashsum": ["abc123  a.jpg"]})
        if path == "/core/stats":
            return httpx.Response(200, json={"bytes": 10, "transferring": [{"bytes": 4}]})
        return httpx.Response(200, json={})

    daemon = RcloneDaemon("rclone")
    daemon.port = 1
    daemon._http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://127.0.0.1:1/")
    client = DaemonRcloneClient("rclone", daemon=daemon)

    assert (await client.lsjson("onedrive:"))[0]["Path"] == "a.jpg"
    assert await client.stat("gdrive:", "missing.jpg") is None
    assert (await client.stat("gdrive:", "a.jpg"))["Hashes"]["md5"] == "x"
    await client.copyfile("onedrive:", "a.jpg", "gdrive:", "b.jpg")
    with pytest.raises(RcloneError, match="quota exceeded"):
        await client.copyfile("onedrive:", "boom", "gdrive:", "b.jpg")
    assert await client.hashsum("onedrive:", "a.jpg", "md5") == "abc123"
    assert (await client.stats())["bytes"] == 10
    await client.deletefile("gdrive,use_trash=true:", "a.jpg")

    paths = [p for p, _ in seen]
    assert "/operations/copyfile" in paths and "/operations/deletefile" in paths
    copy_body = next(b for p, b in seen if p == "/operations/copyfile")
    assert copy_body == {"srcFs": "onedrive:", "srcRemote": "a.jpg", "dstFs": "gdrive:", "dstRemote": "b.jpg"}
    list_body = next(b for p, b in seen if p == "/operations/list")
    assert list_body["opt"]["showHash"] and list_body["opt"]["recurse"] and list_body["opt"]["fastList"]
    await client.copyfile("onedrive:", "a.jpg", "gdrive:", "b.jpg", ignore_existing=True)
    ignore_body = [b for p, b in seen if p == "/operations/copyfile"][-1]
    assert ignore_body["_config"] == {"IgnoreExisting": True}
    await daemon._http.aclose()


# --------------------------------------------------------------------------- repo adapter


class RecordingClient(LocalPythonClient):
    def __init__(self):
        super().__init__()
        self.deleted = []

    async def deletefile(self, fs, remote):
        self.deleted.append((fs, remote))


async def test_trash_first_delete_semantics(tmp_path):
    client = RecordingClient()
    drive = RcloneRepo(RepoSpec("source", "gdrive:Photos", "drive"), client)
    onedrive = RcloneRepo(RepoSpec("source", "onedrive:", "onedrive"), client)
    await drive.delete_file("a.jpg", use_trash=True)
    await drive.delete_file("b.jpg", use_trash=False)
    await onedrive.delete_file("c.jpg", use_trash=True)
    await onedrive.delete_file("d.jpg", use_trash=False)
    assert client.deleted == [
        ("gdrive,use_trash=true:Photos", "a.jpg"),
        ("gdrive,use_trash=false:Photos", "b.jpg"),
        ("onedrive:", "c.jpg"),
        ("onedrive,hard_delete=true:", "d.jpg"),
    ]

    # Local "trash" moves files into .cloudhop/trash instead of deleting them.
    (tmp_path / "x").mkdir()
    (tmp_path / "x" / "f.txt").write_text("hi")
    local = RcloneRepo(RepoSpec("source", str(tmp_path), "local"), LocalPythonClient())
    note = await local.delete_file("x/f.txt", use_trash=True, trash_tag="t1")
    assert not (tmp_path / "x" / "f.txt").exists()
    assert (tmp_path / ".cloudhop" / "trash" / "t1" / "x" / "f.txt").read_text() == "hi"
    assert "moved" in note
    assert all(not i.path.startswith(".cloudhop") for i in await local.list_items())


async def test_local_client_rejects_unsafe_paths(tmp_path):
    client = LocalPythonClient()
    with pytest.raises(RcloneError):
        await client.cat(str(tmp_path), "../outside.txt")


# --------------------------------------------------------------------------- real rclone integration


RCLONE = find_rclone()
needs_rclone = pytest.mark.skipif(RCLONE is None, reason="rclone not installed")


@needs_rclone
async def test_real_rclone_cli_and_daemon_local_roundtrip(tmp_path):
    src, dst = tmp_path / "src dir", tmp_path / "dst"
    (src / "sub folder").mkdir(parents=True)
    (src / "sub folder" / "a #1.txt").write_bytes(b"hello")
    dst.mkdir()
    for client in (CliRcloneClient(RCLONE), DaemonRcloneClient(RCLONE)):
        async with client:
            s = RcloneRepo(RepoSpec("source", str(src), "local"), client)
            t = RcloneRepo(RepoSpec("target", str(dst), "local"), client)
            items = await s.list_items()
            assert [i.path for i in items] == ["sub folder/a #1.txt"]
            assert items[0].hashes.md5 == "5d41402abc4b2a76b9719d911017c592"
            await s.copy_to("sub folder/a #1.txt", t, f"out {client.kind}/b.txt", ignore_existing=True)
            stat = await t.stat_item(f"out {client.kind}/b.txt")
            assert stat is not None and stat.size == 5 and stat.hashes.sha256
            # Verify ignore_existing=True never overwrites an existing different file.
            occupied = dst / f"out {client.kind}" / "keep.txt"
            occupied.write_bytes(b"existing-content")
            await s.copy_to("sub folder/a #1.txt", t, f"out {client.kind}/keep.txt", ignore_existing=True)
            assert occupied.read_bytes() == b"existing-content"
            assert await t.stat_item("nope.txt") is None
            assert await s.hashsum("sub folder/a #1.txt", "quickxor") == _quickxor(b"hello")
            await t.write_bytes(".cloudhop/layout.json", b'{"tool":"cloudhop"}')
            assert await t.read_layout_manifest() == {"tool": "cloudhop"}
            about = await t.about()
            assert about.get("free", 0) > 0
