"""Media classification, folder-structure profiling, capture dates, sidecar pairing
and structure-respecting target path mapping."""

from __future__ import annotations

import json
import posixpath
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone

from ..models import CloudItem, FileCategory, FolderProfile, FolderRole, MediaStructureProfile
from ..rclone.conventions import conventions_for

PHOTO_EXTS = {
    ".jpg", ".jpeg", ".jpe", ".png", ".heic", ".heif", ".gif", ".bmp", ".tif", ".tiff", ".webp", ".avif",
    ".dng", ".raw", ".cr2", ".cr3", ".nef", ".arw", ".orf", ".rw2", ".raf", ".srw", ".pef",
}
VIDEO_EXTS = {
    ".mp4", ".mov", ".m4v", ".avi", ".mkv", ".3gp", ".3g2", ".wmv", ".mts", ".m2ts", ".webm", ".hevc", ".mpg", ".mpeg",
}
MEDIA_EXTS = PHOTO_EXTS | VIDEO_EXTS
SIDECAR_EXTS = {".aae", ".xmp"}

# Google Takeout JSON sidecars:
#   IMG_1.jpg.json, IMG_1.jpg.supplemental-metadata.json (and truncated forms such as
#   ".supplemental-metad.json" / ".suppl.json"), IMG_1.jpg(1).json -> IMG_1(1).jpg
_MEDIA_EXT_ALT = "|".join(sorted((e[1:] for e in MEDIA_EXTS), key=len, reverse=True))
_TAKEOUT_RE = re.compile(
    rf"^(?P<stem>.+?)\.(?P<ext>{_MEDIA_EXT_ALT})"
    r"(?:\.(?:s|su|sup|supp|suppl|supple|supplem|suppleme|supplemen|supplement|supplementa|supplemental"
    r"(?:-(?:m|me|met|meta|metad|metada|metadat|metadata)?)?))?"
    r"(?P<dup>\(\d+\))?\.json$",
    re.IGNORECASE,
)

# Folder names that indicate loose, disorganized media.
DISORGANIZED_SEGMENTS = {
    "desktop", "downloads", "download", "misc", "miscellaneous", "backup", "backups", "old", "temp", "tmp",
    "new folder", "untitled folder", "whatsapp", "whatsapp images", "whatsapp video", "telegram", "unsorted",
    "inbox", "stuff", "random", "to sort", "transfer", "copy", "phone", "phone backup", "export", "exports",
    "documents", "my documents", "kakaotalk", "line", "uploads", "download", "movies",
    # Korean / Japanese Windows & OneDrive names
    "바탕 화면", "다운로드", "문서", "새 폴더", "기타", "백업", "임시",
    "デスクトップ", "ダウンロード", "ドキュメント", "新しいフォルダー",
}
_NEW_FOLDER_RE = re.compile(r"^(new folder|untitled folder|새 폴더|新しいフォルダー)( \(\d+\)| \d+)?$", re.IGNORECASE)

# Localized names of the OneDrive / Windows special folders (OneDrive creates them in the
# account's language, e.g. Korean "사진/카메라 앨범" instead of "Pictures/Camera Roll").
PICTURES_NAMES = [
    "Pictures", "Photos", "My Pictures", "Images",
    "사진",                       # Korean
    "画像", "ピクチャ", "写真",     # Japanese
    "图片", "圖片", "相片", "照片",  # Chinese
    "Bilder", "Imágenes", "Immagini", "Afbeeldingen", "Imagens", "Obrazy", "Изображения",
]
CAMERA_ROLL_NAMES = [
    "Camera Roll", "카메라 앨범", "カメラ ロール", "本机照片", "相機膠卷", "Eigene Aufnahmen",
    "Pellicule", "Álbum de cámara", "Rullino", "Filmrol", "Rolo da Câmera", "Album aparatu", "Альбом камеры",
]
SCREENSHOT_NAMES = [
    "Screenshots", "스크린샷", "スクリーンショット", "屏幕截图", "螢幕擷取畫面", "Bildschirmfotos",
    "Captures d’écran", "Captures d'écran", "Capturas de pantalla", "Schermafbeeldingen", "Снимки экрана",
]
SAVED_PICTURE_NAMES = [
    "Saved Pictures", "저장된 사진", "保存済みの写真", "Gespeicherte Bilder", "Images enregistrées",
    "Imágenes guardadas", "Opgeslagen afbeeldingen",
]
SAMSUNG_GALLERY_NAMES = ["Samsung Gallery", "삼성 갤러리"]


def _alt(names: list[str]) -> str:
    return "(?:" + "|".join(re.escape(n) for n in names) + ")"


_PIC = _alt(PICTURES_NAMES)

_ANY = r"(?:[^/]+/)*?"  # app folders are recognised at any depth (e.g. nested phone backups)

# Official photo/drive app folders: (regex over folder path, root group). When several
# match, the deepest root wins (".../삼성 갤러리/DCIM/Camera" beats ".../삼성 갤러리").
APP_MANAGED_PATTERNS: list[re.Pattern[str]] = [
    re.compile(rf"^(?P<root>{_ANY}{_alt(CAMERA_ROLL_NAMES)})(?:/|$)", re.IGNORECASE),
    re.compile(rf"^(?P<root>{_ANY}{_alt(SAMSUNG_GALLERY_NAMES)})(?:/|$)", re.IGNORECASE),
    re.compile(rf"^(?P<root>{_ANY}{_alt(SCREENSHOT_NAMES)})(?:/|$)", re.IGNORECASE),
    re.compile(rf"^(?P<root>{_PIC}/{_alt(SAVED_PICTURE_NAMES)})(?:/|$)", re.IGNORECASE),
    re.compile(rf"^(?P<root>{_ANY}Takeout/(?:Google Photos|Google 포토|Google フォト|Google Fotos|Google Foto))(?:/|$)",
               re.IGNORECASE),
    re.compile(rf"^(?P<root>{_ANY}(?:Google Photos|Google 포토))(?:/|$)", re.IGNORECASE),
    re.compile(rf"^(?P<root>{_ANY}Camera Uploads)(?:/|$)", re.IGNORECASE),
    re.compile(rf"^(?P<root>{_ANY}DCIM(?:/Camera|/\d{{3}}[A-Z_]{{5}})?)(?:/|$)", re.IGNORECASE),
]

# Containers stripped from curated album names: Pictures/Trips/Kyoto -> Trips/Kyoto.
ALBUM_CONTAINERS = {n.lower() for n in PICTURES_NAMES} | {
    "albums", "앨범", "videos", "my videos", "동영상", "ビデオ", "视频", "影片", "videos", "vidéos",
}

_DATE_SEGMENT_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"^(19|20)\d{2}/(0[1-9]|1[0-2])$"), "{YYYY}/{MM}"),
    (re.compile(r"^(19|20)\d{2}/(0[1-9]|1[0-2])/(0[1-9]|[12]\d|3[01])$"), "{YYYY}/{MM}/{DD}"),
    (re.compile(r"^(19|20)\d{2}-(0[1-9]|1[0-2])$"), "{YYYY}-{MM}"),
    (re.compile(r"^(19|20)\d{2}$"), "{YYYY}"),
    (re.compile(r"^Photos from (19|20)\d{2}$", re.IGNORECASE), "Photos from {YYYY}"),
    (re.compile(r"^(19|20)\d{2}/(19|20)\d{2}-(0[1-9]|1[0-2])$"), "{YYYY}/{YYYY}-{MM}"),
]

_DATED_FOLDER_RE = re.compile(
    r"^(?P<prefix>(?:.+/)?)(?P<date>(?:19|20)\d{2}(?:/(?:0[1-9]|1[0-2])(?:/(?:0[1-9]|[12]\d|3[01]))?)?"
    r"|(?:19|20)\d{2}-(?:0[1-9]|1[0-2])|Photos from (?:19|20)\d{2})$",
    re.IGNORECASE,
)

_FILENAME_DATE_RE = re.compile(
    r"(?<!\d)(?P<y>(?:19|20)\d{2})[-_.]?(?P<m>0[1-9]|1[0-2])[-_.]?(?P<d>0[1-9]|[12]\d|3[01])"
    r"(?:[ _T.-]?(?P<H>[01]\d|2[0-3])[-_.:h]?(?P<M>[0-5]\d)[-_.:m]?(?P<S>[0-5]\d))?(?!\d)"
)
_FOLDER_DATE_RE = re.compile(r"(?:^|/)(?P<y>(?:19|20)\d{2})(?:[/-](?P<m>0[1-9]|1[0-2]))?(?:/|$)")
_PHOTOS_FROM_RE = re.compile(r"Photos from (?P<y>(?:19|20)\d{2})", re.IGNORECASE)


# --------------------------------------------------------------------------- classification


def is_media_name(name: str) -> bool:
    return posixpath.splitext(name)[1].lower() in MEDIA_EXTS


def takeout_parent_name(name: str) -> str | None:
    """Return the media file name a Google Takeout JSON sidecar belongs to, or None."""
    m = _TAKEOUT_RE.match(name)
    if not m:
        return None
    dup = m.group("dup") or ""
    return f"{m.group('stem')}{dup}.{m.group('ext')}"


def is_sidecar_name(name: str) -> bool:
    ext = posixpath.splitext(name)[1].lower()
    return ext in SIDECAR_EXTS or takeout_parent_name(name) is not None


def media_category(name: str) -> FileCategory | None:
    ext = posixpath.splitext(name)[1].lower()
    if ext in PHOTO_EXTS:
        return FileCategory.PHOTO
    if ext in VIDEO_EXTS:
        return FileCategory.VIDEO
    if is_sidecar_name(name):
        return FileCategory.SIDECAR
    return None


# --------------------------------------------------------------------------- folder roles


@dataclass
class FolderClassification:
    role: FolderRole
    app_root: str = ""
    album_name: str = ""
    date_pattern: str = ""


def detect_date_pattern(relative: str) -> str:
    """Detect a date folder pattern such as ``2024/05`` -> ``{YYYY}/{MM}``."""
    relative = relative.strip("/")
    for pattern, template in _DATE_SEGMENT_PATTERNS:
        if pattern.match(relative):
            return template
    return ""


def _is_disorganized_segment(segment: str) -> bool:
    s = segment.strip().lower()
    return s in DISORGANIZED_SEGMENTS or bool(_NEW_FOLDER_RE.match(s))


def album_name_for(folder: str) -> str:
    parts = [p for p in folder.split("/") if p]
    while parts and parts[0].lower() in ALBUM_CONTAINERS:
        parts.pop(0)
    return "/".join(parts) or (folder.split("/")[-1] if folder else "")


def classify_folder(folder: str) -> FolderClassification:
    folder = folder.strip("/")
    roots = [m.group("root") for p in APP_MANAGED_PATTERNS if (m := p.match(folder))]
    for root in sorted(roots, key=len, reverse=True)[:1]:
        remainder = folder[len(root):].strip("/")
        if not remainder:
            return FolderClassification(FolderRole.APP_MANAGED, app_root=root)
        date_pattern = detect_date_pattern(remainder)
        if date_pattern:
            return FolderClassification(FolderRole.APP_MANAGED, app_root=root, date_pattern=date_pattern)
        # Non-date subfolders inside an app folder are user albums
        # (e.g. Takeout/Google Photos/Kyoto Trip) unless they are just generic containers.
        album = album_name_for(remainder)
        if all(part.lower() in ALBUM_CONTAINERS for part in remainder.split("/")):
            return FolderClassification(FolderRole.APP_MANAGED, app_root=root)
        return FolderClassification(FolderRole.CURATED_ALBUM, album_name=album)
    # Date-structured folders (2026, 2024/05, Photos/2024/05, Photos from 2019) at the top of the
    # selected path or under a generic media container are a dated library, not an album named "2026".
    m = _DATED_FOLDER_RE.match(folder)
    if m:
        prefix = (m.group("prefix") or "").rstrip("/")
        if prefix == "" or prefix.lower() in ALBUM_CONTAINERS:
            return FolderClassification(
                FolderRole.APP_MANAGED, app_root=prefix, date_pattern=detect_date_pattern(m.group("date"))
            )
    if not folder:
        return FolderClassification(FolderRole.DISORGANIZED)
    if any(_is_disorganized_segment(seg) for seg in folder.split("/")):
        return FolderClassification(FolderRole.DISORGANIZED)
    return FolderClassification(FolderRole.CURATED_ALBUM, album_name=album_name_for(folder))


def profile_media_structure(
    items: list[CloudItem], repo: str, backend_type: str
) -> MediaStructureProfile:
    """Classify every media folder and detect the repo's dominant media root/date pattern."""
    per_folder: dict[str, list[CloudItem]] = defaultdict(list)
    for item in items:
        if is_media_name(item.name):
            per_folder[item.folder].append(item)

    folders: list[FolderProfile] = []
    root_counts: Counter[str] = Counter()
    pattern_counts: Counter[str] = Counter()
    for folder, media in sorted(per_folder.items()):
        cls = classify_folder(folder)
        fp = FolderProfile(
            folder=folder,
            role=cls.role,
            media_count=len(media),
            media_bytes=sum(max(0, i.size) for i in media),
            app_root=cls.app_root,
            album_name=cls.album_name,
            date_pattern=cls.date_pattern,
        )
        folders.append(fp)
        if cls.role is FolderRole.APP_MANAGED:
            root_counts[cls.app_root] += len(media)
            pattern_counts[cls.date_pattern] += len(media)

    conv = conventions_for(backend_type)
    if root_counts:
        media_root = root_counts.most_common(1)[0][0]
        dated = Counter({p: c for p, c in pattern_counts.items() if p})
        date_pattern = dated.most_common(1)[0][0] if dated else conv.date_pattern
        detected_from = "structure"
    else:
        media_root, date_pattern, detected_from = conv.media_root, conv.date_pattern, "conventions"
    return MediaStructureProfile(
        repo=repo,
        backend_type=backend_type,
        media_root=media_root,
        date_pattern=date_pattern,
        folders=folders,
        total_media=sum(f.media_count for f in folders),
        detected_from=detected_from,
    )


# --------------------------------------------------------------------------- capture dates


def parse_takeout_json(data: bytes | str) -> datetime | None:
    try:
        obj = json.loads(data)
    except (ValueError, TypeError):
        return None
    if not isinstance(obj, dict):
        return None
    for key in ("photoTakenTime", "creationTime"):
        value = obj.get(key)
        if isinstance(value, dict) and value.get("timestamp"):
            try:
                ts = int(str(value["timestamp"]))
            except ValueError:
                continue
            if ts > 0:
                return datetime.fromtimestamp(ts, tz=timezone.utc)
    return None


def date_from_filename(name: str) -> datetime | None:
    m = _FILENAME_DATE_RE.search(name)
    if not m:
        return None
    try:
        return datetime(
            int(m.group("y")), int(m.group("m")), int(m.group("d")),
            int(m.group("H") or 0), int(m.group("M") or 0), int(m.group("S") or 0),
            tzinfo=timezone.utc,
        )
    except ValueError:
        return None


def date_from_folder(folder: str) -> datetime | None:
    m = _PHOTOS_FROM_RE.search(folder)
    if m:
        return datetime(int(m.group("y")), 1, 1, tzinfo=timezone.utc)
    m = _FOLDER_DATE_RE.search(folder)
    if m:
        return datetime(int(m.group("y")), int(m.group("m") or 1), 1, tzinfo=timezone.utc)
    return None


_EXIF_KEYS = ("exif-datetime-original", "datetimeoriginal", "date-time-original", "photo-taken-time", "taken-time")


def date_from_metadata(metadata: dict) -> datetime | None:
    from ..rclone.backend import parse_rclone_time

    lowered = {str(k).lower(): v for k, v in (metadata or {}).items()}
    for key in _EXIF_KEYS:
        if lowered.get(key):
            text = str(lowered[key])
            # EXIF style "2024:05:01 10:11:12"
            m = re.match(r"^(\d{4}):(\d{2}):(\d{2})[ T](\d{2}):(\d{2}):(\d{2})", text)
            if m:
                return datetime(*map(int, m.groups()), tzinfo=timezone.utc)
            parsed = parse_rclone_time(text)
            if parsed:
                return parsed
    return None


def resolve_capture_date(item: CloudItem, takeout_date: datetime | None = None) -> None:
    """Set ``item.taken_at`` using EXIF > Takeout JSON > filename > folder > modtime."""
    for source, value in (
        ("exif", date_from_metadata(item.metadata)),
        ("takeout", takeout_date),
        ("filename", date_from_filename(item.name)),
        ("folder", date_from_folder(item.folder)),
        ("mtime", item.mod_time),
    ):
        if value is not None:
            item.taken_at = value
            item.taken_at_source = source
            return


# --------------------------------------------------------------------------- sidecar pairing


def pair_sidecars(items: list[CloudItem]) -> dict[str, str]:
    """Map sidecar item_id -> parent media item_id (same folder only)."""
    by_folder: dict[str, list[CloudItem]] = defaultdict(list)
    for item in items:
        by_folder[item.folder].append(item)

    pairs: dict[str, str] = {}
    for folder_items in by_folder.values():
        media = [i for i in folder_items if is_media_name(i.name)]
        if not media:
            continue
        by_name = {i.name.lower(): i for i in media}
        by_stem: dict[str, list[CloudItem]] = defaultdict(list)
        for i in media:
            by_stem[posixpath.splitext(i.name)[0].lower()].append(i)

        def best_for_stem(stem: str) -> CloudItem | None:
            candidates = by_stem.get(stem.lower())
            if not candidates:
                return None
            # Prefer stills over videos (Live Photo .HEIC + .MOV share a stem).
            candidates = sorted(candidates, key=lambda c: (c.extension not in PHOTO_EXTS, c.name))
            return candidates[0]

        for item in folder_items:
            if is_media_name(item.name):
                continue
            parent: CloudItem | None = None
            takeout = takeout_parent_name(item.name)
            if takeout:
                parent = by_name.get(takeout.lower())
            elif item.extension in SIDECAR_EXTS:
                stem = posixpath.splitext(item.name)[0]
                parent = by_name.get(stem.lower())  # IMG_1.jpg.xmp
                if parent is None:
                    parent = best_for_stem(stem)
                if parent is None:
                    # iOS edits: IMG_O1234.AAE belongs to IMG_1234 / IMG_E1234
                    m = re.match(r"^IMG_O(\d+)$", stem, re.IGNORECASE)
                    if m:
                        parent = best_for_stem(f"IMG_{m.group(1)}") or best_for_stem(f"IMG_E{m.group(1)}")
            if parent is not None:
                pairs[item.item_id] = parent.item_id
    return pairs


def sidecar_target_name(sidecar_name: str, parent_old_name: str, parent_new_name: str) -> str:
    """Rename a sidecar so it follows a renamed (disambiguated) parent."""
    if parent_old_name == parent_new_name:
        return sidecar_name
    old_stem, new_stem = posixpath.splitext(parent_old_name)[0], posixpath.splitext(parent_new_name)[0]
    lower = sidecar_name.lower()
    if takeout_parent_name(sidecar_name):
        if lower.startswith(parent_old_name.lower()):
            return parent_new_name + sidecar_name[len(parent_old_name):]
        return parent_new_name + ".json"
    if lower.startswith(parent_old_name.lower()):
        return parent_new_name + sidecar_name[len(parent_old_name):]
    if lower.startswith(old_stem.lower()):
        return new_stem + sidecar_name[len(old_stem):]
    m = re.match(r"^IMG_O(\d+)(\..+)$", sidecar_name, re.IGNORECASE)
    if m:
        return f"{new_stem}{m.group(2)}"
    return sidecar_name


# --------------------------------------------------------------------------- target mapping


def render_date_pattern(pattern: str, when: datetime) -> str:
    return (
        pattern.replace("{YYYY}", f"{when.year:04d}")
        .replace("{MM}", f"{when.month:02d}")
        .replace("{DD}", f"{when.day:02d}")
    ).strip("/")


def map_media_target(
    item: CloudItem,
    folder: FolderClassification,
    media_root: str,
    date_pattern: str,
    organize_loose_by_date: bool,
) -> tuple[str, str]:
    """Return (target_path, reason) for a media file."""
    root = media_root.strip("/")

    def dated(reason: str) -> tuple[str, str]:
        if item.taken_at is not None and date_pattern:
            sub = render_date_pattern(date_pattern, item.taken_at)
            return posixpath.join(root, sub, item.name), f"{reason} by {item.taken_at_source} date"
        if item.taken_at is not None:
            return posixpath.join(root, item.name), reason
        return posixpath.join(root, "Undated", item.name), f"{reason} (no capture date)"

    if folder.role is FolderRole.APP_MANAGED:
        return dated("app-managed media mapped into target media root")
    if folder.role is FolderRole.CURATED_ALBUM:
        album = folder.album_name or posixpath.basename(item.folder) or "Album"
        return posixpath.join(root, "Albums", album, item.name), f"curated album '{album}' preserved"
    if organize_loose_by_date:
        return dated("loose media organized")
    return posixpath.join(root, "Unsorted", item.path), "loose media kept under Unsorted"
