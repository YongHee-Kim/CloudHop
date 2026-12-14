"""Local CloudHop configuration: ``~/.cloudhop/config.yaml`` and ``rules.yaml``."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .models import FileCategory

# Category -> top-level folder of the unified, cloud-agnostic layout.
DEFAULT_UNIFIED_RULES: dict[str, str] = {
    FileCategory.DOCUMENT.value: "01_Documents",
    FileCategory.SPREADSHEET.value: "01_Documents",
    FileCategory.PRESENTATION.value: "01_Documents",
    FileCategory.PROJECT.value: "02_Work_and_Projects",
    FileCategory.CODE.value: "02_Work_and_Projects",
    FileCategory.AUDIO.value: "03_Audio_and_Music",
    FileCategory.ARCHIVE.value: "04_Archives_and_Backups",
    FileCategory.INSTALLER.value: "05_Apps_and_Installers",
    FileCategory.OTHER.value: "06_Inbox_Unsorted",
}


def home_dir() -> Path:
    override = os.environ.get("CLOUDHOP_HOME")
    return Path(override) if override else Path.home() / ".cloudhop"


def sessions_dir() -> Path:
    path = home_dir() / "sessions"
    path.mkdir(parents=True, exist_ok=True)
    return path


def reports_dir() -> Path:
    path = home_dir() / "reports"
    path.mkdir(parents=True, exist_ok=True)
    return path


def demo_dir() -> Path:
    return home_dir() / "demo_sandbox"


@dataclass
class OrganizationRules:
    """Merged unified-layout rules (user ``rules.yaml`` over the defaults)."""

    folders: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_UNIFIED_RULES))
    extensions: dict[str, str] = field(default_factory=dict)  # ".ext" -> category value

    def folder_for(self, category: FileCategory | str) -> str:
        key = category.value if isinstance(category, FileCategory) else str(category)
        # OTHER always has a valid fallback; never KeyError.
        return self.folders.get(key) or self.folders.get(FileCategory.OTHER.value) or "06_Inbox_Unsorted"

    @property
    def top_level_folders(self) -> list[str]:
        return sorted(set(self.folders.values()))


def coerce_rules(data: dict[str, Any] | None) -> OrganizationRules:
    rules = OrganizationRules()
    if not isinstance(data, dict):
        return rules
    valid = {c.value for c in FileCategory}
    for key, value in (data.get("folders") or {}).items():
        key = str(key).lower()
        if key in valid and isinstance(value, str) and value.strip():
            rules.folders[key] = value.strip().strip("/")
    for ext, category in (data.get("extensions") or {}).items():
        ext = str(ext).lower()
        ext = ext if ext.startswith(".") else f".{ext}"
        if str(category).lower() in valid:
            rules.extensions[ext] = str(category).lower()
    rules.folders.setdefault(FileCategory.OTHER.value, DEFAULT_UNIFIED_RULES[FileCategory.OTHER.value])
    return rules


def load_rules(path: Path | None = None) -> OrganizationRules:
    path = path or home_dir() / "rules.yaml"
    if not path.exists():
        return OrganizationRules()
    try:
        return coerce_rules(yaml.safe_load(path.read_text(encoding="utf-8")))
    except (OSError, yaml.YAMLError):
        return OrganizationRules()


def save_rules(rules: OrganizationRules, path: Path | None = None) -> Path:
    path = path or home_dir() / "rules.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump({"folders": rules.folders, "extensions": rules.extensions}, sort_keys=True),
        encoding="utf-8",
    )
    return path


@dataclass
class AppConfig:
    rclone_path: str | None = None
    concurrency: int = 4
    use_daemon: bool = True
    takeout_json_reads: int = 2000  # max Takeout sidecars to read for capture dates


def load_config(path: Path | None = None) -> AppConfig:
    path = path or home_dir() / "config.yaml"
    cfg = AppConfig()
    if not path.exists():
        return cfg
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return cfg
    if isinstance(data, dict):
        if isinstance(data.get("rclone_path"), str):
            cfg.rclone_path = data["rclone_path"]
        try:
            cfg.concurrency = max(1, min(32, int(data.get("concurrency", cfg.concurrency))))
            cfg.takeout_json_reads = max(0, int(data.get("takeout_json_reads", cfg.takeout_json_reads)))
        except (TypeError, ValueError):
            pass
        cfg.use_daemon = bool(data.get("use_daemon", cfg.use_daemon))
    return cfg
