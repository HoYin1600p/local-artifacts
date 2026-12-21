"""Packaged skill bundle, manifest, install, and uninstall helpers."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from importlib import resources
from pathlib import Path

from local_artifacts import __version__
from local_artifacts.mcp_client.fs_utils import atomic_write_bytes

SKILL_DIR_NAME = "local-artifacts"
MANIFEST_FILENAME = ".installed-manifest.json"


@dataclass(frozen=True)
class SkillOpOptions:
    """Operation flags shared across skill install/uninstall helpers."""

    uninstall: bool = False
    dry_run: bool = False
    force: bool = False


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _load_skill_bundle(harness: str) -> dict[str, bytes]:
    """Load packaged skill files for ``harness`` via ``importlib.resources``."""
    base = resources.files("local_artifacts.resources.skills")
    skill_md = base.joinpath(harness, SKILL_DIR_NAME, "SKILL.md").read_bytes()
    authoring_ref = base.joinpath("common", "authoring-reference.md").read_bytes()
    return {
        "SKILL.md": skill_md,
        "authoring-reference.md": authoring_ref,
    }


def _read_manifest_files(skill_dir: Path) -> dict[str, str] | None:
    manifest_path = skill_dir / MANIFEST_FILENAME
    if not manifest_path.is_file():
        return None
    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    if isinstance(raw, dict) and isinstance(raw.get("files"), dict):
        return {str(k): str(v) for k, v in raw["files"].items()}
    return None


def _is_safe_manifest_filename(rel_name: str) -> bool:
    """Allow only plain basenames inside ``skill_dir`` (no traversal or separators)."""
    if not rel_name or rel_name in {".", ".."}:
        return False
    p = Path(rel_name)
    return not p.is_absolute() and len(p.parts) == 1 and "/" not in rel_name and "\\" not in rel_name


def _diff_manifested_bundle(
    skill_dir: Path,
    bundle: dict[str, bytes],
    manifest_hashes: Mapping[str, str],
    *,
    include_obsolete: bool = False,
) -> list[str]:
    """Compare on-disk files against manifest hashes, optionally including obsolete tracked files."""
    modified: list[str] = []
    for rel_name, expected_bytes in bundle.items():
        dest = skill_dir / rel_name
        if not dest.is_file():
            continue
        current_hash = _sha256_bytes(dest.read_bytes())
        expected_recorded = manifest_hashes.get(rel_name)
        if expected_recorded is None:
            if current_hash != _sha256_bytes(expected_bytes):
                modified.append(rel_name)
        elif current_hash != expected_recorded:
            modified.append(rel_name)

    if include_obsolete:
        for rel_name, recorded_hash in sorted(manifest_hashes.items()):
            if rel_name in bundle or rel_name == MANIFEST_FILENAME:
                continue
            if not _is_safe_manifest_filename(rel_name):
                continue
            dest = skill_dir / rel_name
            if not dest.is_file():
                continue
            try:
                current_hash = _sha256_bytes(dest.read_bytes())
            except OSError:
                modified.append(rel_name)
                continue
            if current_hash != recorded_hash:
                modified.append(rel_name)
    return modified


def _find_modified_skill_files(
    skill_dir: Path,
    bundle: dict[str, bytes],
    *,
    include_obsolete: bool = False,
) -> list[str]:
    """Return list of installed files that appear user-modified compared to manifest."""
    if not skill_dir.exists():
        return []
    manifest_path = skill_dir / MANIFEST_FILENAME
    if manifest_path.is_file():
        try:
            loaded = _read_manifest_files(skill_dir)
            if loaded is None:
                return sorted(bundle.keys())
        except (ValueError, OSError):
            return sorted(bundle.keys())
        return _diff_manifested_bundle(
            skill_dir,
            bundle,
            loaded,
            include_obsolete=include_obsolete,
        )

    # Existing skill files with no manifest may be user-authored; only flag if content differs.
    modified: list[str] = []
    for rel_name, expected_bytes in bundle.items():
        dest = skill_dir / rel_name
        if dest.is_file() and dest.read_bytes() != expected_bytes:
            modified.append(rel_name)
    return modified


def _resolve_uninstall_targets(skill_dir: Path, bundle: dict[str, bytes]) -> set[str]:
    tracked_names: set[str] = set(bundle.keys())
    try:
        manifest_files = _read_manifest_files(skill_dir)
        if manifest_files is not None:
            tracked_names = {n for n in manifest_files if _is_safe_manifest_filename(n)}
    except (ValueError, OSError):
        pass
    tracked_names.add(MANIFEST_FILENAME)
    return tracked_names


def _uninstall_skill_dir(
    harness: str,
    skill_dir: Path,
    opts: SkillOpOptions,
) -> tuple[bool, list[str], str | None]:
    actions: list[str] = []
    if not skill_dir.exists():
        actions.append(f"Skill directory not present: {skill_dir}")
        return False, actions, None

    bundle = _load_skill_bundle(harness)
    if not opts.force:
        modified = _find_modified_skill_files(skill_dir, bundle, include_obsolete=True)
        if modified:
            msg = (
                f"Refusing to delete user-modified skill file(s) in {skill_dir}: "
                f"{', '.join(modified)}. Re-run with --force to remove."
            )
            return True, actions, msg

    tracked_names = _resolve_uninstall_targets(skill_dir, bundle)
    for rel_name in sorted(tracked_names):
        dest = skill_dir / rel_name
        if dest.is_file() or dest.is_symlink():
            actions.append(f"Remove tracked skill file: {dest}")
            if not opts.dry_run:
                dest.unlink(missing_ok=True)

    remaining: list[str] = []
    if skill_dir.is_dir():
        for child in skill_dir.iterdir():
            if opts.dry_run and child.name in tracked_names:
                continue
            remaining.append(child.name)

    warning: str | None = None
    if not remaining:
        actions.append(f"Remove empty skill directory: {skill_dir}")
        if not opts.dry_run:
            try:
                skill_dir.rmdir()
            except OSError:
                warning = f"Could not remove skill directory {skill_dir}; it is not empty."
    else:
        remaining_list = ", ".join(sorted(remaining))
        actions.append(f"Kept non-empty skill directory {skill_dir} (untracked: {remaining_list})")
        warning = f"Preserved untracked file(s) in {skill_dir}: {remaining_list}."
    return False, actions, warning


def _install_skill_dir(
    harness: str,
    skill_dir: Path,
    opts: SkillOpOptions,
) -> tuple[bool, list[str], str | None]:
    actions: list[str] = []
    bundle = _load_skill_bundle(harness)
    if not opts.force:
        modified = _find_modified_skill_files(skill_dir, bundle, include_obsolete=False)
        if modified:
            msg = (
                f"Refusing to overwrite user-modified skill file(s) in {skill_dir}: "
                f"{', '.join(modified)}. Re-run with --force to overwrite."
            )
            return True, actions, msg

    manifest_data = {
        "version": __version__,
        "harness": harness,
        "files": {name: _sha256_bytes(content) for name, content in sorted(bundle.items())},
    }
    manifest_bytes = (json.dumps(manifest_data, indent=2) + "\n").encode("utf-8")

    needs_write = False
    for name, content in bundle.items():
        dest = skill_dir / name
        if not dest.is_file() or dest.read_bytes() != content:
            needs_write = True
            actions.append(f"Write skill file: {dest}")
    manifest_path = skill_dir / MANIFEST_FILENAME
    if not manifest_path.is_file() or manifest_path.read_bytes() != manifest_bytes:
        needs_write = True
        actions.append(f"Write manifest: {manifest_path}")

    if not needs_write:
        actions.append(f"Skill files already up to date in {skill_dir}")
        return False, actions, None

    if not opts.dry_run:
        skill_dir.mkdir(parents=True, exist_ok=True)
        for name, content in bundle.items():
            atomic_write_bytes(skill_dir / name, content)
        atomic_write_bytes(manifest_path, manifest_bytes)
    return False, actions, None


def install_or_remove_skill(
    harness: str,
    skill_dir: Path,
    opts: SkillOpOptions,
) -> tuple[bool, list[str], str | None]:
    """Install or uninstall packaged skills, guarding against clobbering user edits."""
    if opts.uninstall:
        return _uninstall_skill_dir(harness, skill_dir, opts)
    return _install_skill_dir(harness, skill_dir, opts)
