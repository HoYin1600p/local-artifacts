"""Allowlisted offline vendor asset manifest loader and path resolver."""

from __future__ import annotations

import importlib.resources as importlib_resources
import json
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

_SERVER_DIR = Path(__file__).resolve().parent
_VENDOR_DIR = _SERVER_DIR.parent / "resources" / "vendor"


@dataclass(frozen=True)
class VendorAsset:
    alias: str
    display_name: str
    version: str
    filename: str
    sha256: str
    license: str
    source_url: str
    global_symbol: str
    legacy_paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class VendorManifest:
    manifest_version: int
    libraries: dict[str, VendorAsset]
    vendor_dir: Path
    _by_filename: dict[str, VendorAsset] = field(repr=False)
    _by_path: dict[str, VendorAsset] = field(repr=False)

    def resolve_vendor_path(self, raw_url: str) -> VendorAsset | None:
        """Resolve a relative ``/vendor/...`` URL to an allowlisted asset, if any."""
        parsed = urlsplit(raw_url.strip())
        if parsed.scheme or parsed.netloc:
            return None
        path = parsed.path
        if not path.startswith("/vendor/"):
            return None
        if ".." in path or "\\" in path:
            return None
        exact = self._by_path.get(path.lower())
        if exact is not None:
            return exact
        filename = path[len("/vendor/") :]
        return self._by_filename.get(filename.lower())

    def get_filename(self, filename: str) -> Path | None:
        """Return safe disk path ONLY for allowlisted content-addressed filenames."""
        if not filename or "/" in filename or "\\" in filename or ".." in filename:
            return None
        asset = self._by_filename.get(filename.lower())
        if asset is None or asset.filename != filename:
            return None
        candidate = (self.vendor_dir / asset.filename).resolve()
        if candidate.parent != self.vendor_dir.resolve() or not candidate.is_file():
            return None
        return candidate


def _locate_vendor_dir() -> Path:
    try:
        ref = importlib_resources.files("local_artifacts.resources").joinpath("vendor")
        path = Path(str(ref))
        if (path / "vendor-manifest.json").is_file():
            return path
    except (ModuleNotFoundError, FileNotFoundError, OSError):
        pass
    return _VENDOR_DIR


@lru_cache(maxsize=4)
def load_vendor_manifest(vendor_dir: str | None = None) -> VendorManifest:
    """Load and index ``vendor-manifest.json`` from package resources or path."""
    resolved_dir = Path(vendor_dir) if vendor_dir else _locate_vendor_dir()
    manifest_path = resolved_dir / "vendor-manifest.json"
    if not manifest_path.is_file():
        return VendorManifest(
            manifest_version=0,
            libraries={},
            vendor_dir=resolved_dir,
            _by_filename={},
            _by_path={},
        )
    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    libraries: dict[str, VendorAsset] = {}
    by_filename: dict[str, VendorAsset] = {}
    by_path: dict[str, VendorAsset] = {}

    for alias, entry in (raw.get("libraries") or {}).items():
        legacy = tuple(str(p) for p in entry.get("legacy_paths", ()))
        asset = VendorAsset(
            alias=str(alias).lower(),
            display_name=str(entry.get("display_name", alias)),
            version=str(entry.get("version", "")),
            filename=str(entry.get("filename", "")),
            sha256=str(entry.get("sha256", "")),
            license=str(entry.get("license", "")),
            source_url=str(entry.get("source_url", "")),
            global_symbol=str(entry.get("global_symbol", "")),
            legacy_paths=legacy,
        )
        libraries[asset.alias] = asset
        if asset.filename:
            by_filename[asset.filename.lower()] = asset
            by_path[f"/vendor/{asset.filename}".lower()] = asset
        for lp in legacy:
            by_path[lp.lower()] = asset

    return VendorManifest(
        manifest_version=int(raw.get("manifest_version", 1)),
        libraries=libraries,
        vendor_dir=resolved_dir,
        _by_filename=by_filename,
        _by_path=by_path,
    )
