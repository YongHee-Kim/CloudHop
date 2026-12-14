from __future__ import annotations

from datetime import datetime, timezone

import pytest

from cloudhop.config import DEFAULT_UNIFIED_RULES, OrganizationRules, coerce_rules, load_rules
from cloudhop.core.media import (
    classify_folder,
    date_from_filename,
    detect_date_pattern,
    map_media_target,
    pair_sidecars,
    parse_takeout_json,
    profile_media_structure,
    resolve_capture_date,
    sidecar_target_name,
    takeout_parent_name,
)
from cloudhop.core.organizer import (
    apply_manifest_rules,
    classify_file,
    detect_project_roots,
    disambiguate,
    parse_manifest,
    render_manifest,
    sanitize_path,
    unified_target,
)
from cloudhop.models import CloudItem, FileCategory, FolderRole


def item(path: str, size: int = 10, **kw) -> CloudItem:
    return CloudItem(item_id=path, path=path, size=size, **kw)


# --------------------------------------------------------------------------- folder roles


@pytest.mark.parametrize(
    "folder,role,extra",
    [
        ("Pictures/Camera Roll/2024/05", FolderRole.APP_MANAGED, "{YYYY}/{MM}"),
        ("Pictures/Camera Roll", FolderRole.APP_MANAGED, ""),
        ("Pictures/Samsung Gallery", FolderRole.APP_MANAGED, ""),
        ("Pictures/Screenshots", FolderRole.APP_MANAGED, ""),
        ("Google Photos/2023/12", FolderRole.APP_MANAGED, "{YYYY}/{MM}"),
        ("Takeout/Google Photos/Photos from 2019", FolderRole.APP_MANAGED, "Photos from {YYYY}"),
        ("Camera Uploads", FolderRole.APP_MANAGED, ""),
        ("Pictures/Trips/Kyoto 2025", FolderRole.CURATED_ALBUM, "Trips/Kyoto 2025"),
        ("Albums/Wedding", FolderRole.CURATED_ALBUM, "Wedding"),
        ("Takeout/Google Photos/Kyoto Trip", FolderRole.CURATED_ALBUM, "Kyoto Trip"),
        ("2026", FolderRole.APP_MANAGED, "{YYYY}"),
        ("2024/05", FolderRole.APP_MANAGED, "{YYYY}/{MM}"),
        ("Photos/2024/05", FolderRole.APP_MANAGED, "{YYYY}/{MM}"),
        ("Photos from 2019", FolderRole.APP_MANAGED, "Photos from {YYYY}"),
        ("Trips/2024", FolderRole.CURATED_ALBUM, "Trips/2024"),
        ("", FolderRole.DISORGANIZED, ""),
        ("Desktop/Backup", FolderRole.DISORGANIZED, ""),
        ("Downloads", FolderRole.DISORGANIZED, ""),
        ("New folder (3)", FolderRole.DISORGANIZED, ""),
        ("WhatsApp", FolderRole.DISORGANIZED, ""),
    ],
)
def test_classify_folder(folder, role, extra):
    cls = classify_folder(folder)
    assert cls.role is role
    if role is FolderRole.APP_MANAGED:
        assert cls.date_pattern == extra
    if role is FolderRole.CURATED_ALBUM:
        assert cls.album_name == extra


def test_detect_date_pattern():
    assert detect_date_pattern("2024/05") == "{YYYY}/{MM}"
    assert detect_date_pattern("2024") == "{YYYY}"
    assert detect_date_pattern("2024-05") == "{YYYY}-{MM}"
    assert detect_date_pattern("Holiday") == ""


def test_profile_detects_destination_structure_and_falls_back_to_conventions():
    target = [item("Google Photos/2024/01/a.jpg"), item("Google Photos/2023/12/b.jpg"), item("Docs/x.pdf")]
    p = profile_media_structure(target, "target", "drive")
    assert (p.media_root, p.date_pattern, p.detected_from) == ("Google Photos", "{YYYY}/{MM}", "structure")
    empty = profile_media_structure([item("Docs/x.pdf")], "target", "onedrive")
    assert (empty.media_root, empty.date_pattern, empty.detected_from) == (
        "Pictures/Camera Roll", "{YYYY}/{MM}", "conventions"
    )


# --------------------------------------------------------------------------- takeout & dates


@pytest.mark.parametrize(
    "name,parent",
    [
        ("IMG_1234.jpg.json", "IMG_1234.jpg"),
        ("IMG_1234.jpg.supplemental-metadata.json", "IMG_1234.jpg"),
        ("IMG_1234.jpg.supplemental-metad.json", "IMG_1234.jpg"),
        ("IMG_1234.jpg.suppl.json", "IMG_1234.jpg"),
        ("IMG_1234.jpg(1).json", "IMG_1234(1).jpg"),
        ("IMG_1234.HEIC.supplemental-metadata(2).json", "IMG_1234(2).HEIC"),
        ("VID_1.mp4.json", "VID_1.mp4"),
        ("metadata.json", None),
        ("package.json", None),
    ],
)
def test_takeout_parent_name(name, parent):
    assert takeout_parent_name(name) == parent


def test_parse_takeout_json():
    dt = parse_takeout_json('{"photoTakenTime": {"timestamp": "1562241600"}}')
    assert dt == datetime(2019, 7, 4, 12, tzinfo=timezone.utc)
    assert parse_takeout_json("not json") is None
    assert parse_takeout_json('{"creationTime": {"timestamp": "0"}}') is None


def test_capture_date_precedence():
    exif = datetime(2020, 1, 1, tzinfo=timezone.utc)
    i = item("Downloads/IMG_20240512_101500.jpg", metadata={"exif-datetime-original": "2020:01:01 00:00:00"},
             mod_time=datetime(2025, 1, 1, tzinfo=timezone.utc))
    resolve_capture_date(i, takeout_date=datetime(2019, 1, 1, tzinfo=timezone.utc))
    assert (i.taken_at, i.taken_at_source) == (exif, "exif")
    j = item("Downloads/IMG_20240512_101500.jpg")
    resolve_capture_date(j, takeout_date=datetime(2019, 1, 1, tzinfo=timezone.utc))
    assert j.taken_at_source == "takeout"
    k = item("Downloads/IMG_20240512_101500.jpg")
    resolve_capture_date(k)
    assert k.taken_at == datetime(2024, 5, 12, 10, 15, tzinfo=timezone.utc) and k.taken_at_source == "filename"
    assert date_from_filename("Screenshot_2024-03-01-10-00-00.png").month == 3
    assert date_from_filename("WhatsApp Image 2024-07-04 at 18.30.00.jpeg").day == 4
    assert date_from_filename("DSC_0001.JPG") is None


# --------------------------------------------------------------------------- sidecars


def test_pair_sidecars_all_patterns():
    items = [
        item("A/IMG_1.HEIC"), item("A/IMG_1.MOV"), item("A/IMG_1.AAE"),
        item("A/IMG_E2.JPG"), item("A/IMG_2.JPG"), item("A/IMG_O2.AAE"),
        item("B/photo.jpg"), item("B/photo.jpg.xmp"), item("B/photo.xmp"),
        item("T/IMG_9.jpg"), item("T/IMG_9.jpg.supplemental-metadata.json"),
        item("T/IMG_9(1).jpg"), item("T/IMG_9.jpg(1).json"),
        item("C/orphan.aae"),
    ]
    pairs = pair_sidecars(items)
    assert pairs["A/IMG_1.AAE"] == "A/IMG_1.HEIC"  # prefer stills over Live Photo video
    assert pairs["A/IMG_O2.AAE"] == "A/IMG_2.JPG"
    assert pairs["B/photo.jpg.xmp"] == "B/photo.jpg"
    assert pairs["B/photo.xmp"] == "B/photo.jpg"
    assert pairs["T/IMG_9.jpg.supplemental-metadata.json"] == "T/IMG_9.jpg"
    assert pairs["T/IMG_9.jpg(1).json"] == "T/IMG_9(1).jpg"
    assert "C/orphan.aae" not in pairs


def test_sidecar_follows_renamed_parent():
    assert sidecar_target_name("IMG_1.jpg.json", "IMG_1.jpg", "IMG_1 (2).jpg") == "IMG_1 (2).jpg.json"
    assert sidecar_target_name("IMG_1.AAE", "IMG_1.HEIC", "IMG_1 (2).HEIC") == "IMG_1 (2).AAE"
    assert sidecar_target_name("IMG_9.jpg(1).json", "IMG_9(1).jpg", "IMG_9(1) (2).jpg") == "IMG_9(1) (2).jpg.json"
    assert sidecar_target_name("x.xmp", "x.jpg", "x.jpg") == "x.xmp"


def test_map_media_target_roles():
    when = datetime(2024, 5, 12, tzinfo=timezone.utc)
    app = item("Pictures/Camera Roll/2024/05/a.jpg", taken_at=when, taken_at_source="filename")
    path, _ = map_media_target(app, classify_folder(app.folder), "Google Photos", "{YYYY}/{MM}", True)
    assert path == "Google Photos/2024/05/a.jpg"
    album = item("Pictures/Trips/Kyoto 2025/k.jpg", taken_at=when)
    path, _ = map_media_target(album, classify_folder(album.folder), "Google Photos", "{YYYY}/{MM}", True)
    assert path == "Google Photos/Albums/Trips/Kyoto 2025/k.jpg"
    loose = item("Desktop/Backup/l.jpg", taken_at=when, taken_at_source="mtime")
    path, _ = map_media_target(loose, classify_folder(loose.folder), "Google Photos", "{YYYY}/{MM}", False)
    assert path == "Google Photos/Unsorted/Desktop/Backup/l.jpg"
    path, _ = map_media_target(loose, classify_folder(loose.folder), "Google Photos", "{YYYY}/{MM}", True)
    assert path == "Google Photos/2024/05/l.jpg"


# --------------------------------------------------------------------------- unified layout


def test_classify_file_categories():
    assert classify_file(item("a.pdf")) is FileCategory.DOCUMENT
    assert classify_file(item("a.xlsx")) is FileCategory.SPREADSHEET
    assert classify_file(item("a.mp3")) is FileCategory.AUDIO
    assert classify_file(item("a.7z")) is FileCategory.ARCHIVE
    assert classify_file(item("a.msi")) is FileCategory.INSTALLER
    assert classify_file(item("a.jpg")) is FileCategory.PHOTO
    assert classify_file(item("a.xyz")) is FileCategory.OTHER
    doc = item("Budget", size=-1, mime_type="application/vnd.google-apps.spreadsheet")
    assert classify_file(doc) is FileCategory.SPREADSHEET


def test_project_roots_are_outermost_and_kept_intact():
    items = [
        item("Code/app/pyproject.toml"), item("Code/app/src/main.py"), item("Code/app/sub/package.json"),
        item("Code/app/.git/HEAD"), item("Code/tool/.git/config"), item("Code/tool/README.md"),
        item("pyproject.toml"),
    ]
    roots = detect_project_roots(items)
    assert roots == ["Code/app", "Code/tool"]
    rules = OrganizationRules()
    target, reason = unified_target(item("Code/app/sub/package.json"), FileCategory.CODE, rules, roots)
    assert target == "02_Work_and_Projects/app/sub/package.json" and "intact" in reason


def test_unified_targets_topic_year_and_idempotence():
    rules = OrganizationRules()
    doc = item("Documents/Taxes/2023 Return.pdf")
    assert unified_target(doc, FileCategory.DOCUMENT, rules, [])[0] == "01_Documents/Taxes/2023 Return.pdf"
    loose = item("notes.txt", mod_time=datetime(2023, 6, 1, tzinfo=timezone.utc))
    assert unified_target(loose, FileCategory.DOCUMENT, rules, [])[0] == "01_Documents/2023/notes.txt"
    song = item("Music/Artist/Album/01.mp3")
    assert unified_target(song, FileCategory.AUDIO, rules, [])[0] == "03_Audio_and_Music/Artist/Album/01.mp3"
    already = item("01_Documents/2024/x.docx")
    assert unified_target(already, FileCategory.DOCUMENT, rules, [])[0] == "01_Documents/2024/x.docx"
    other = item("Downloads/mystery.bin")
    assert unified_target(other, FileCategory.OTHER, rules, [])[0] == "06_Inbox_Unsorted/mystery.bin"


def test_rules_merge_never_loses_other_fallback(isolated_home):
    rules = coerce_rules({"folders": {"document": "Docs", "other": ""}, "extensions": {"sketch": "document"}})
    assert rules.folder_for(FileCategory.DOCUMENT) == "Docs"
    assert rules.folder_for(FileCategory.OTHER) == DEFAULT_UNIFIED_RULES["other"]
    assert rules.folder_for("not-a-category") == DEFAULT_UNIFIED_RULES["other"]
    assert classify_file(item("design.sketch"), rules) is FileCategory.DOCUMENT
    (isolated_home).mkdir(parents=True, exist_ok=True)
    (isolated_home / "rules.yaml").write_text("folders:\n  audio: Music\n", encoding="utf-8")
    assert load_rules().folder_for(FileCategory.AUDIO) == "Music"
    assert load_rules().folder_for(FileCategory.OTHER) == "06_Inbox_Unsorted"


# --------------------------------------------------------------------------- sanitization


@pytest.mark.parametrize(
    "raw,clean",
    [
        ('Docs/Budget: 2024?.xlsx', "Docs/Budget_ 2024_.xlsx"),
        ("Docs/a|b<c>d*e\"f#g%h.txt", "Docs/a_b_c_d_e_f_g_h.txt"),
        (" lead/trail . /x.txt", "lead/trail/x.txt"),
        ("CON.txt", "_CON.txt"),
        ("x/nul", "x/_nul"),
        ("ok/fine name.txt", "ok/fine name.txt"),
    ],
)
def test_sanitize_path(raw, clean):
    assert sanitize_path(raw)[0] == clean


def test_sanitize_long_path_and_disambiguation():
    long = "a/" + "x" * 300 + ".jpg"
    fixed, reasons = sanitize_path(long)
    assert len(fixed) <= 240 and fixed.endswith(".jpg") and reasons
    used: set[str] = {"photos/img.jpg"}
    assert disambiguate("Photos/IMG.jpg", used) == "Photos/IMG (2).jpg"
    assert disambiguate("Photos/IMG.jpg", used) == "Photos/IMG (3).jpg"
    assert disambiguate("Photos/other.jpg", used) == "Photos/other.jpg"


def test_manifest_roundtrip_and_adoption():
    rules = OrganizationRules()
    data = render_manifest(rules, "Google Photos", "{YYYY}/{MM}", source_fs="onedrive:", plan_id="p1")
    parsed = parse_manifest(data)
    assert parsed["media_root"] == "Google Photos" and parsed["date_pattern"] == "{YYYY}/{MM}"
    parsed["folders"]["document"] = "Docs"
    assert apply_manifest_rules(rules, parsed).folder_for(FileCategory.DOCUMENT) == "Docs"
    assert parse_manifest(b'{"tool": "other"}') is None
    assert parse_manifest(b"garbage") is None


@pytest.mark.parametrize(
    "folder,role,detail",
    [
        ("사진/카메라 앨범/2024/05", FolderRole.APP_MANAGED, "사진/카메라 앨범"),
        ("사진/스크린샷", FolderRole.APP_MANAGED, "사진/스크린샷"),
        ("사진/저장된 사진", FolderRole.APP_MANAGED, "사진/저장된 사진"),
        ("사진/제주도 여행", FolderRole.CURATED_ALBUM, "제주도 여행"),
        ("사진/2023", FolderRole.APP_MANAGED, "사진"),
        ("바탕 화면/새 폴더 (2)", FolderRole.DISORGANIZED, ""),
        ("画像/カメラ ロール/2024/01", FolderRole.APP_MANAGED, "画像/カメラ ロール"),
    ],
)
def test_localized_onedrive_folders(folder, role, detail):
    cls = classify_folder(folder)
    assert cls.role is role
    assert (cls.app_root if role is FolderRole.APP_MANAGED else cls.album_name) == detail


def test_localized_document_topics():
    rules = OrganizationRules()
    doc = item("문서/세금/2023.pdf")
    assert unified_target(doc, FileCategory.DOCUMENT, rules, [])[0] == "01_Documents/세금/2023.pdf"


@pytest.mark.parametrize(
    "folder,role,detail",
    [
        ("사진/Camera Roll/2026", FolderRole.APP_MANAGED, "사진/Camera Roll"),
        ("사진/사진원본/카메라 앨범", FolderRole.APP_MANAGED, "사진/사진원본/카메라 앨범"),
        ("사진/사진원본/삼성 갤러리/DCIM/Camera", FolderRole.APP_MANAGED, "사진/사진원본/삼성 갤러리/DCIM/Camera"),
        ("사진/사진원본/삼성 갤러리/Google Photos/2019/05", FolderRole.APP_MANAGED,
         "사진/사진원본/삼성 갤러리/Google Photos"),
        ("사진/사진원본/삼성 갤러리/Pictures", FolderRole.APP_MANAGED, "사진/사진원본/삼성 갤러리"),
        ("사진/사진원본/삼성 갤러리/Between", FolderRole.CURATED_ALBUM, "Between"),
        ("사진/사진원본/결혼식사진", FolderRole.CURATED_ALBUM, "사진원본/결혼식사진"),
        ("사진/KakaoTalk", FolderRole.DISORGANIZED, ""),
    ],
)
def test_nested_phone_backups(folder, role, detail):
    cls = classify_folder(folder)
    assert cls.role is role
    assert (cls.app_root if role is FolderRole.APP_MANAGED else cls.album_name) == detail
