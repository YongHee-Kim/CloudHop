"""Unified non-media layout, cohesive project detection, cross-cloud filename
sanitization and the ``.cloudhop/layout.json`` manifest."""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
from datetime import datetime, timezone
from typing import Any

from ..config import OrganizationRules
from ..models import CloudItem, FileCategory
from .media import media_category

DOCUMENT_EXTS = {
    ".pdf", ".doc", ".docx", ".odt", ".rtf", ".txt", ".md", ".pages", ".tex", ".epub", ".mobi", ".html", ".htm",
    ".one", ".msg", ".eml", ".vcf", ".ics",
}
SPREADSHEET_EXTS = {".xls", ".xlsx", ".xlsm", ".ods", ".csv", ".tsv", ".numbers"}
PRESENTATION_EXTS = {".ppt", ".pptx", ".odp", ".key"}
CODE_EXTS = {
    ".py", ".js", ".ts", ".tsx", ".jsx", ".java", ".c", ".h", ".cpp", ".hpp", ".cs", ".go", ".rs", ".rb", ".php",
    ".swift", ".kt", ".sh", ".ps1", ".bat", ".sql", ".ipynb", ".json", ".yaml", ".yml", ".toml", ".xml",
}
AUDIO_EXTS = {".mp3", ".wav", ".flac", ".aac", ".m4a", ".ogg", ".oga", ".wma", ".aiff", ".aif", ".opus", ".mid", ".midi"}
ARCHIVE_EXTS = {".zip", ".rar", ".7z", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".zst", ".iso", ".bak", ".img", ".vhd", ".vhdx"}
INSTALLER_EXTS = {".exe", ".msi", ".msix", ".appx", ".dmg", ".pkg", ".apk", ".deb", ".rpm", ".appimage", ".xapk"}

GOOGLE_MIME_CATEGORY = {
    "application/vnd.google-apps.document": FileCategory.DOCUMENT,
    "application/vnd.google-apps.spreadsheet": FileCategory.SPREADSHEET,
    "application/vnd.google-apps.presentation": FileCategory.PRESENTATION,
}

PROJECT_MARKERS = {
    "pyproject.toml", "setup.py", "package.json", "cargo.toml", "go.mod", "makefile", "dockerfile",
    "pom.xml", "build.gradle", "build.gradle.kts", "cmakelists.txt", "composer.json", "gemfile",
}
PROJECT_MARKER_SUFFIXES = (".sln", ".csproj", ".xcodeproj")

# Folder names stripped when deriving a "topic" subfolder for non-media files.
CONTAINER_SEGMENTS = {
    "documents", "my documents", "docs", "music", "my music", "audio", "downloads", "download", "desktop",
    "misc", "miscellaneous", "files", "stuff", "new folder", "untitled folder", "inbox", "unsorted", "temp", "tmp",
    "archives", "archive", "backup", "backups", "installers", "apps", "software", "setup",
    "문서", "바탕 화면", "다운로드", "음악", "기타", "백업", "앱",
    "ドキュメント", "デスクトップ", "ダウンロード", "ミュージック",
}

ILLEGAL_CHARS_RE = re.compile(r'[:*?"<>|#%\\\x00-\x1f]')
RESERVED_NAMES = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
MAX_PATH = 240

MANIFEST_VERSION = 1


# --------------------------------------------------------------------------- classification


def classify_file(item: CloudItem, rules: OrganizationRules | None = None) -> FileCategory:
    media = media_category(item.name)
    if media is not None:
        return media
    if item.mime_type in GOOGLE_MIME_CATEGORY:
        return GOOGLE_MIME_CATEGORY[item.mime_type]
    ext = item.extension
    if rules and ext in rules.extensions:
        return FileCategory(rules.extensions[ext])
    for exts, category in (
        (DOCUMENT_EXTS, FileCategory.DOCUMENT),
        (SPREADSHEET_EXTS, FileCategory.SPREADSHEET),
        (PRESENTATION_EXTS, FileCategory.PRESENTATION),
        (AUDIO_EXTS, FileCategory.AUDIO),
        (ARCHIVE_EXTS, FileCategory.ARCHIVE),
        (INSTALLER_EXTS, FileCategory.INSTALLER),
        (CODE_EXTS, FileCategory.CODE),
    ):
        if ext in exts:
            return category
    return FileCategory.OTHER


# --------------------------------------------------------------------------- projects


def detect_project_roots(items: list[CloudItem]) -> list[str]:
    """Return outermost folders that look like cohesive projects (never split these)."""
    roots: set[str] = set()
    for item in items:
        parts = item.path.split("/")
        if ".git" in parts[:-1]:
            idx = parts.index(".git")
            roots.add("/".join(parts[:idx]))
            continue
        name = item.name.lower()
        if name in PROJECT_MARKERS or name.endswith(PROJECT_MARKER_SUFFIXES):
            roots.add(item.folder)
    roots.discard("")  # a whole drive root is never treated as one project
    outer = sorted(roots, key=lambda r: (r.count("/"), r))
    result: list[str] = []
    for root in outer:
        if not any(root == r or root.startswith(r + "/") for r in result):
            result.append(root)
    return sorted(result)


def project_root_for(path: str, project_roots: list[str]) -> str | None:
    for root in project_roots:
        if path.startswith(root + "/"):
            return root
    return None


# --------------------------------------------------------------------------- sanitization


def sanitize_segment(segment: str) -> str:
    cleaned = ILLEGAL_CHARS_RE.sub("_", segment).strip(" ")
    cleaned = cleaned.rstrip(". ")
    if not cleaned:
        cleaned = "_"
    stem = cleaned.split(".", 1)[0].lower()
    if stem in RESERVED_NAMES:
        cleaned = "_" + cleaned
    return cleaned


def sanitize_path(path: str, max_len: int = MAX_PATH) -> tuple[str, list[str]]:
    """Make a relative path safe on every major cloud. Returns (path, reasons)."""
    reasons: list[str] = []
    parts = [p for p in path.split("/") if p != ""]
    out: list[str] = []
    for part in parts:
        fixed = sanitize_segment(part)
        if fixed != part:
            if ILLEGAL_CHARS_RE.search(part):
                reasons.append("illegal characters replaced")
            if part != part.strip(" ") or part.rstrip(". ") != part.rstrip(" ") or part.endswith("."):
                reasons.append("leading/trailing spaces or dots removed")
            if part.split(".", 1)[0].strip().lower() in RESERVED_NAMES:
                reasons.append("reserved Windows name escaped")
        out.append(fixed)
    result = "/".join(out)
    if len(result) > max_len:
        folder, name = posixpath.split(result)
        stem, ext = posixpath.splitext(name)
        digest = hashlib.sha1(result.encode("utf-8")).hexdigest()[:8]
        budget = max(8, max_len - len(folder) - len(ext) - 10)
        name = f"{stem[:budget]}~{digest}{ext}"
        result = posixpath.join(folder, name)
        if len(result) > max_len:  # folder itself too long: flatten into a short folder
            result = posixpath.join(folder[: max(1, max_len - len(name) - 1)].rstrip("/ ."), name)
        reasons.append(f"path shortened to <= {max_len} characters")
    return result, sorted(set(reasons))


def disambiguate(path: str, used: set[str], case_insensitive: bool = True) -> str:
    """Return a free path, adding `` (2)``, `` (3)``... before the extension."""

    def key(p: str) -> str:
        return p.lower() if case_insensitive else p

    if key(path) not in used:
        used.add(key(path))
        return path
    folder, name = posixpath.split(path)
    stem, ext = posixpath.splitext(name)
    n = 2
    while True:
        candidate = posixpath.join(folder, f"{stem} ({n}){ext}")
        if key(candidate) not in used:
            used.add(key(candidate))
            return candidate
        n += 1


# --------------------------------------------------------------------------- unified layout


def _topic_path(folder: str, unified_tops: set[str]) -> str:
    parts = [p for p in folder.split("/") if p]
    if parts and parts[0] in unified_tops:
        parts = parts[1:]
    while parts and parts[0].strip().lower() in CONTAINER_SEGMENTS:
        parts.pop(0)
    return "/".join(p for p in parts if p.strip().lower() not in CONTAINER_SEGMENTS)


def unified_target(
    item: CloudItem,
    category: FileCategory,
    rules: OrganizationRules,
    project_roots: list[str],
) -> tuple[str, str]:
    """Return (target_path, reason) for a non-media file in the unified layout."""
    tops = set(rules.top_level_folders)
    first = item.path.split("/", 1)[0]
    if first in tops and "/" in item.path:
        return item.path, "already in unified layout"
    project = project_root_for(item.path, project_roots)
    if project is not None:
        name = posixpath.basename(project)
        rel = item.path[len(project) + 1:]
        top = rules.folder_for(FileCategory.PROJECT)
        return posixpath.join(top, name, rel), f"project '{name}' kept intact"
    top = rules.folder_for(category)
    topic = _topic_path(item.folder, tops)
    if topic:
        return posixpath.join(top, topic, item.name), f"{category.value} -> {top} (topic folder kept)"
    if top == rules.folder_for(FileCategory.DOCUMENT) and category in (
        FileCategory.DOCUMENT, FileCategory.SPREADSHEET, FileCategory.PRESENTATION
    ):
        when = item.mod_time or datetime.now(timezone.utc)
        return posixpath.join(top, f"{when.year:04d}", item.name), f"{category.value} -> {top} grouped by year"
    return posixpath.join(top, item.name), f"{category.value} -> {top}"


# --------------------------------------------------------------------------- manifest


def render_manifest(
    rules: OrganizationRules,
    media_root: str,
    date_pattern: str,
    *,
    source_fs: str = "",
    plan_id: str = "",
) -> bytes:
    data = {
        "tool": "cloudhop",
        "version": MANIFEST_VERSION,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "media_root": media_root,
        "date_pattern": date_pattern,
        "albums_folder": posixpath.join(media_root, "Albums"),
        "unsorted_folder": posixpath.join(media_root, "Unsorted"),
        "folders": dict(sorted(rules.folders.items())),
        "last_hop": {"from": source_fs, "plan_id": plan_id},
    }
    return json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8")


def parse_manifest(data: bytes | str | dict[str, Any] | None) -> dict[str, Any] | None:
    if data is None:
        return None
    if not isinstance(data, dict):
        try:
            data = json.loads(data)
        except (ValueError, TypeError):
            return None
    if not isinstance(data, dict) or data.get("tool") != "cloudhop":
        return None
    folders = data.get("folders")
    return {
        "media_root": str(data.get("media_root") or "") or None,
        "date_pattern": str(data.get("date_pattern") or "") or None,
        "folders": {str(k): str(v) for k, v in folders.items()} if isinstance(folders, dict) else {},
        "version": data.get("version", MANIFEST_VERSION),
    }


def apply_manifest_rules(rules: OrganizationRules, manifest: dict[str, Any] | None) -> OrganizationRules:
    """Adopt the destination's existing unified folder names so hops converge."""
    if not manifest or not manifest.get("folders"):
        return rules
    merged = OrganizationRules(folders=dict(rules.folders), extensions=dict(rules.extensions))
    for key, value in manifest["folders"].items():
        if key in merged.folders and value:
            merged.folders[key] = value
    return merged
