"""Archive files in a Unity Catalog volume, read through the Files API (the app has no /Volumes mount)."""

from __future__ import annotations

from typing import Any


class VolumeFS:
    """Read-only: what ``archive.verify_archive`` needs. The app's principal has READ VOLUME on the archive."""

    def __init__(self, workspace: Any) -> None:
        self.w = workspace

    def read_bytes(self, path: str) -> bytes:
        r = self.w.files.download(path)
        return bytes(r.contents.read()) if r.contents is not None else b""

    def exists(self, path: str) -> bool:
        try:
            self.w.files.get_metadata(path)
            return True
        except Exception:
            return self.is_dir(path)

    def is_dir(self, path: str) -> bool:
        try:
            self.w.files.get_directory_metadata(path)
            return True
        except Exception:
            return False

    def list(self, path: str) -> list[str]:
        try:
            return sorted(str(e.name) for e in self.w.files.list_directory_contents(path) if e.name)
        except Exception:
            return []
