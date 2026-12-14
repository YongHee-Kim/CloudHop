"""Provider conventions keyed by rclone backend type.

Known providers get their native media layout as the default target structure;
everything else falls back to sensible generic defaults.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ProviderConventions:
    backend_type: str
    display_name: str
    media_root: str
    date_pattern: str
    case_insensitive: bool = False
    supports_trash: bool = True
    allows_duplicate_names: bool = False
    hash_types: tuple[str, ...] = ()
    max_path: int = 240


_REGISTRY: dict[str, ProviderConventions] = {
    "onedrive": ProviderConventions(
        "onedrive", "Microsoft OneDrive", "Pictures/Camera Roll", "{YYYY}/{MM}",
        case_insensitive=True, hash_types=("quickxor", "sha1", "sha256"), max_path=400,
    ),
    "drive": ProviderConventions(
        "drive", "Google Drive", "Google Photos", "{YYYY}/{MM}",
        allows_duplicate_names=True, hash_types=("md5", "sha1", "sha256"), max_path=32000,
    ),
    "dropbox": ProviderConventions(
        "dropbox", "Dropbox", "Camera Uploads", "{YYYY}", case_insensitive=True, hash_types=(),
    ),
    "box": ProviderConventions("box", "Box", "Photos", "{YYYY}/{MM}", case_insensitive=True, hash_types=("sha1",)),
    "pcloud": ProviderConventions("pcloud", "pCloud", "My Pictures", "{YYYY}/{MM}", hash_types=("sha1", "sha256")),
    "iclouddrive": ProviderConventions("iclouddrive", "iCloud Drive", "Photos", "{YYYY}/{MM}", case_insensitive=True),
    "s3": ProviderConventions("s3", "Amazon S3 / compatible", "Photos", "{YYYY}/{MM}", supports_trash=False, hash_types=("md5",)),
    "mega": ProviderConventions("mega", "MEGA", "Camera Uploads", "{YYYY}/{MM}"),
    "webdav": ProviderConventions("webdav", "WebDAV", "Photos", "{YYYY}/{MM}", supports_trash=False),
    "local": ProviderConventions(
        "local", "Local folder", "Photos", "{YYYY}/{MM}",
        supports_trash=False, hash_types=("sha256", "md5", "quickxor", "sha1"),
    ),
}

GENERIC = ProviderConventions("generic", "Cloud storage", "Photos", "{YYYY}/{MM}", supports_trash=False)


def conventions_for(backend_type: str | None) -> ProviderConventions:
    return _REGISTRY.get((backend_type or "").lower(), GENERIC)


def display_name(backend_type: str | None) -> str:
    return conventions_for(backend_type).display_name if backend_type in _REGISTRY else (backend_type or "Cloud")


def known_backend_types() -> list[str]:
    return list(_REGISTRY)
