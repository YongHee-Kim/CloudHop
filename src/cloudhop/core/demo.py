"""Local Demo Sandbox: simulated ``OneDrive_Demo`` and ``GoogleDrive_Demo`` folders.

rclone treats bare local paths as a native ``local`` backend, so the entire
6-step flow can be tried without signing in to any cloud.
"""

from __future__ import annotations

import json
import os
import random
import shutil
from datetime import datetime, timezone
from pathlib import Path

from ..config import demo_dir


def _media_bytes(seed: str, size: int = 4096, header: bytes = b"\xff\xd8\xff\xe0JFIF") -> bytes:
    rng = random.Random(seed)
    return header + bytes(rng.getrandbits(8) for _ in range(size))


def _write(root: Path, rel: str, data: bytes | str, when: datetime | None = None) -> None:
    path = root.joinpath(*rel.split("/"))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data.encode("utf-8") if isinstance(data, str) else data)
    if when is not None:
        ts = when.timestamp()
        os.utime(path, (ts, ts))


def _dt(y: int, m: int, d: int, hh: int = 12) -> datetime:
    return datetime(y, m, d, hh, tzinfo=timezone.utc)


def _takeout_json(title: str, when: datetime) -> str:
    ts = str(int(when.timestamp()))
    return json.dumps(
        {
            "title": title,
            "photoTakenTime": {"timestamp": ts, "formatted": when.isoformat()},
            "creationTime": {"timestamp": ts},
        },
        indent=2,
    )


def create_demo_sandbox(base: Path | None = None, *, reset: bool = True) -> tuple[Path, Path]:
    """Create the sandbox and return (onedrive_dir, gdrive_dir)."""
    base = Path(base) if base else demo_dir()
    od, gd = base / "OneDrive_Demo", base / "GoogleDrive_Demo"
    if reset:
        for p in (od, gd):
            if p.exists():
                shutil.rmtree(p)
    od.mkdir(parents=True, exist_ok=True)
    gd.mkdir(parents=True, exist_ok=True)

    shared_christmas = _media_bytes("christmas")
    beach = _media_bytes("beach")
    jan_photo = _media_bytes("january")
    recent = _dt(2025, 3, 10)

    # ---------------- OneDrive (source) ----------------
    files: list[tuple[str, bytes | str, datetime | None]] = [
        ("Pictures/Camera Roll/2024/05/IMG_20240512_101500.jpg", beach, _dt(2024, 5, 12)),
        ("Pictures/Camera Roll/2024/05/IMG_20240513_090000.heic", _media_bytes("heic", header=b"\x00\x00\x00\x18ftypheic"), _dt(2024, 5, 13)),
        ("Pictures/Camera Roll/2024/05/IMG_20240513_090000.aae", "<plist><dict><key>adjustmentFormatVersion</key></dict></plist>", _dt(2024, 5, 13)),
        ("Pictures/Camera Roll/2024/06/VID_20240601_120000.mp4", _media_bytes("video", 8192, b"\x00\x00\x00\x20ftypmp42"), _dt(2024, 6, 1)),
        ("Pictures/Camera Roll/2023/12/IMG_20231224_200000.jpg", shared_christmas, _dt(2023, 12, 24)),
        ("Pictures/Screenshots/Screenshot_2024-03-01-10-00-00.png", _media_bytes("shot", header=b"\x89PNG\r\n\x1a\n"), _dt(2024, 3, 1)),
        ("Pictures/Samsung Gallery/20240214_183000.jpg", _media_bytes("valentine"), _dt(2024, 2, 14)),
        ("Pictures/Trips/Kyoto 2025/kyoto_temple.jpg", _media_bytes("temple"), _dt(2025, 4, 2)),
        ("Pictures/Trips/Kyoto 2025/kyoto_temple.xmp", "<x:xmpmeta xmlns:x='adobe:ns:meta/'/>", _dt(2025, 4, 2)),
        ("Pictures/Trips/Kyoto 2025/kyoto_garden.jpg", _media_bytes("garden"), _dt(2025, 4, 3)),
        # Disorganized media, including a source-internal duplicate of the beach photo.
        ("Desktop/Backup/IMG_20240512_101500.jpg", beach, _dt(2024, 5, 12)),
        ("Downloads/photo_from_friend.jpg", _media_bytes("friend"), _dt(2024, 8, 20)),
        ("New folder/DSC_0001.JPG", _media_bytes("dsc"), _dt(2022, 9, 9)),
        ("WhatsApp/WhatsApp Image 2024-07-04 at 18.30.00.jpeg", _media_bytes("whatsapp"), _dt(2024, 7, 4)),
        # Google Takeout export stored in OneDrive (sidecars carry the capture date).
        ("Takeout/Google Photos/Photos from 2019/IMG_0042.jpg", _media_bytes("takeout42"), recent),
        ("Takeout/Google Photos/Photos from 2019/IMG_0042.jpg.supplemental-metadata.json",
         _takeout_json("IMG_0042.jpg", _dt(2019, 7, 4)), recent),
        ("Takeout/Google Photos/Photos from 2019/IMG_0042(1).jpg", _media_bytes("takeout42b"), recent),
        ("Takeout/Google Photos/Photos from 2019/IMG_0042.jpg(1).json",
         _takeout_json("IMG_0042(1).jpg", _dt(2019, 8, 1)), recent),
        # A cohesive project folder (must never be split, even its media).
        ("Projects/my-app/pyproject.toml", "[project]\nname = 'my-app'\n", recent),
        ("Projects/my-app/src/app.py", "print('hello from my-app')\n", recent),
        ("Projects/my-app/.git/HEAD", "ref: refs/heads/main\n", recent),
        ("Projects/my-app/assets/logo.png", _media_bytes("logo", header=b"\x89PNG\r\n\x1a\n"), recent),
        # Loose documents & other non-media files.
        ("Documents/Taxes/2023 Return.pdf", b"%PDF-1.7 demo tax return", _dt(2024, 4, 10)),
        # "#" and "%" are legal on Windows/OneDrive-sync but unsafe for other clouds/URLs.
        ("Documents/Budget #2 (100% final).xlsx", b"PK\x03\x04 demo budget", _dt(2024, 1, 3)),
        ("notes.txt", "Loose note at the drive root\n", _dt(2023, 6, 1)),
        ("CON.txt", "reserved windows name\n", _dt(2023, 6, 2)),
        ("Music/Artist/Album/01 - Song.mp3", _media_bytes("song", header=b"ID3"), _dt(2021, 1, 1)),
        ("Archives/old_backup.zip", b"PK\x05\x06 demo archive", _dt(2020, 2, 2)),
        ("Downloads/setup.exe", b"MZ demo installer", _dt(2024, 9, 9)),
        ("Downloads/mystery.bin", b"\x00\x01\x02 unknown", _dt(2024, 9, 10)),
    ]
    for rel, data, when in files:
        _write(od, rel, data, when)

    # ---------------- Google Drive (destination) ----------------
    target_files: list[tuple[str, bytes | str, datetime | None]] = [
        # Exact cross-repo duplicate of the OneDrive Christmas photo.
        ("Google Photos/2023/12/IMG_20231224_200000.jpg", shared_christmas, _dt(2023, 12, 24)),
        ("Google Photos/2024/01/IMG_20240105_080000.jpg", jan_photo, _dt(2024, 1, 5)),
        # Same name as the OneDrive beach photo but different bytes -> collision-safe rename.
        ("Google Photos/2024/05/IMG_20240512_101500.jpg", _media_bytes("different-beach"), _dt(2024, 5, 12)),
        # Target-internal duplicate.
        ("Backup/IMG_20240105_080000 copy.jpg", jan_photo, _dt(2024, 1, 5)),
        ("01_Documents/2024/existing.docx", b"PK\x03\x04 existing doc", _dt(2024, 2, 2)),
    ]
    for rel, data, when in target_files:
        _write(gd, rel, data, when)
    return od, gd
