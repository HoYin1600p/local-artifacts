"""Generic WebP image optimization utilities for local-artifacts.

Can be used via ``local-artifacts optimize-media`` or imported directly by
publisher scripts::

    from local_artifacts.media_optimize import (
        convert_file_to_webp,
        optimize_images_to_webp,
        save_pil_webp,
    )
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import stat
import sys
import tempfile
import time
import uuid
from array import array
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

SUPPORTED_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff", ".webp"})
DEFAULT_WEBP_QUALITY = 82
DEFAULT_WEBP_METHOD = 4
MAX_WEBP_DIMENSION = 16383

_SIDECAR_OWNER = "local-artifacts-optimize-media"
_SIDECAR_SCHEMA_VERSION = 1
_PIPELINE_VERSION = 2

_U16_MODES = frozenset({"I;16", "I;16L", "I;16B", "I;16N"})

_MISSING_PILLOW_MSG = (
    "Pillow is required for WebP image optimization. "
    "Install it with: pip install 'local-artifacts[media]' (or pip install Pillow)."
)


def default_worker_count() -> int:
    """Return the default parallel worker thread count."""
    return min(8, os.cpu_count() or 4)


def _require_pillow() -> tuple[Any, Any]:
    """Import ``PIL.Image`` and ``PIL.ImageOps`` lazily with an actionable error."""
    try:
        from PIL import Image, ImageOps  # noqa: PLC0415
    except ImportError as exc:
        raise RuntimeError(_MISSING_PILLOW_MSG) from exc
    return Image, ImageOps


def _try_import_image_cms() -> Any | None:
    try:
        from PIL import ImageCms  # noqa: PLC0415

        return ImageCms
    except ImportError:
        return None


def parse_fit_size(raw: str | None) -> tuple[int, int] | None:
    """Parse ``WxH`` (e.g. ``900x1583``) into positive integer ``(width, height)``."""
    if not raw:
        return None
    normalized = raw.strip().lower().replace("*", "x")
    if "x" not in normalized:
        raise ValueError(f"Invalid --fit value {raw!r}; expected WxH (e.g. 900x1583).")
    w_str, _, h_str = normalized.partition("x")
    try:
        w, h = int(w_str.strip()), int(h_str.strip())
    except ValueError as exc:
        raise ValueError(f"Invalid --fit value {raw!r}; expected positive integers WxH.") from exc
    if w < 1 or h < 1:
        raise ValueError(f"--fit dimensions must be positive, got {w}x{h}.")
    if w > MAX_WEBP_DIMENSION or h > MAX_WEBP_DIMENSION:
        raise ValueError(
            f"--fit dimensions must be <= {MAX_WEBP_DIMENSION}px for WebP, got {w}x{h}."
        )
    return w, h


def encode_params_key(
    *,
    quality: int,
    method: int,
    fit_size: tuple[int, int] | None = None,
    max_side: int | None = None,
) -> str:
    """Validate WebP encoding parameters and return a canonical JSON cache key."""
    if not (1 <= quality <= 100):
        raise ValueError(f"quality must be 1..100, got {quality}.")
    if not (0 <= method <= 6):
        raise ValueError(f"method must be 0..6, got {method}.")
    if fit_size is not None and max_side is not None:
        raise ValueError("Specify either fit_size (--fit) or max_side (--max-side), not both.")
    fit_val: list[int] | None = None
    if fit_size is not None:
        fw, fh = int(fit_size[0]), int(fit_size[1])
        if fw < 1 or fh < 1:
            raise ValueError(f"fit_size dimensions must be positive, got {fit_size!r}.")
        if fw > MAX_WEBP_DIMENSION or fh > MAX_WEBP_DIMENSION:
            raise ValueError(
                f"fit_size dimensions must be <= {MAX_WEBP_DIMENSION}px for WebP, got {fw}x{fh}."
            )
        fit_val = [fw, fh]
    max_val: int | None = None
    if max_side is not None:
        max_val = int(max_side)
        if max_val < 1:
            raise ValueError(f"max_side must be >= 1, got {max_side}.")
    return json.dumps(
        {
            "quality": int(quality),
            "method": int(method),
            "fit_size": fit_val,
            "max_side": max_val,
        },
        sort_keys=True,
        separators=(",", ":"),
    )


def _params_sidecar_path(dest: Path) -> Path:
    return dest.with_name(f".{dest.name}.meta.json")


def _read_sidecar(dest: Path) -> dict[str, Any] | None:
    sidecar = _params_sidecar_path(dest)
    try:
        with sidecar.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _is_owned_sidecar(sidecar: dict[str, Any] | None) -> bool:
    if not isinstance(sidecar, dict):
        return False
    return (
        sidecar.get("owner") == _SIDECAR_OWNER
        and sidecar.get("schema_version") == _SIDECAR_SCHEMA_VERSION
        and "params_key" in sidecar
    )


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _replace_with_retry(src: Path, dest: Path, *, attempts: int = 5) -> None:
    """Atomically replace ``dest`` with ``src``, retrying transient Windows locks."""
    for attempt in range(attempts):
        try:
            os.replace(src, dest)
            return
        except OSError as exc:
            winerr = getattr(exc, "winerror", None)
            retryable = isinstance(exc, PermissionError) or winerr in (5, 32)
            if retryable and attempt < attempts - 1:
                time.sleep(0.05 * (2**attempt))
                continue
            raise


def _create_umask_temp(dest: Path, prefix: str, suffix: str) -> Path:
    """Create a sibling temp file respecting the process umask without calling ``os.umask``."""
    for _ in range(32):
        candidate = dest.parent / f"{prefix}{uuid.uuid4().hex[:12]}{suffix}"
        try:
            if os.name == "nt":
                fd = os.open(str(candidate), os.O_WRONLY | os.O_CREAT | os.O_EXCL)
            else:
                # 0o666 lets the OS apply the active process umask thread-safely.
                fd = os.open(str(candidate), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
            os.close(fd)
            return candidate
        except FileExistsError:
            continue
    fd, tmp_name = tempfile.mkstemp(prefix=prefix, suffix=suffix, dir=dest.parent)
    os.close(fd)
    return Path(tmp_name)


def _atomic_write(
    dest: Path,
    prefix: str,
    suffix: str,
    writer: Callable[[Path], Any],
    *,
    before_replace: Callable[[], None] | None = None,
) -> Any:
    """Write via a sibling temp file honoring umask (or preserving existing mode) and replace ``dest``."""
    tmp_path = _create_umask_temp(dest, prefix, suffix)
    try:
        meta = writer(tmp_path)
        if os.name != "nt" and dest.exists():
            os.chmod(tmp_path, stat.S_IMODE(dest.stat().st_mode))
        if before_replace is not None:
            before_replace()
        _replace_with_retry(tmp_path, dest)
        return meta
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


def _source_path_hash(source_path: Path) -> str:
    norm = os.path.normcase(str(source_path.resolve()))
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


def _write_sidecar_payload(dest: Path, payload: dict[str, Any]) -> None:
    sidecar = _params_sidecar_path(dest)

    def _write(tmp_path: Path) -> None:
        with tmp_path.open("w", encoding="utf-8") as fh:
            json.dump(payload, fh, separators=(",", ":"))
            fh.flush()
            os.fsync(fh.fileno())

    _atomic_write(sidecar, f".{dest.stem}.", ".meta.tmp", _write)


def _write_sidecar(
    dest: Path,
    *,
    params_key: str,
    source_path: Path,
    source_stat: os.stat_result,
    dest_size: int,
    dest_sha256: str,
) -> None:
    _write_sidecar_payload(
        dest,
        {
            "owner": _SIDECAR_OWNER,
            "schema_version": _SIDECAR_SCHEMA_VERSION,
            "pipeline_version": _PIPELINE_VERSION,
            "params_key": params_key,
            "source_path_sha256": _source_path_hash(source_path),
            "source_size": int(source_stat.st_size),
            "source_mtime_ns": int(source_stat.st_mtime_ns),
            "dest_size": int(dest_size),
            "dest_sha256": dest_sha256,
        },
    )


def _mark_sidecar_invalid(dest: Path) -> None:
    """Keep ownership marker present while preventing stale cache skips; propagate failures."""
    if _params_sidecar_path(dest).exists():
        _write_sidecar_payload(
            dest,
            {
                "owner": _SIDECAR_OWNER,
                "schema_version": _SIDECAR_SCHEMA_VERSION,
                "pipeline_version": _PIPELINE_VERSION,
                "params_key": None,
                "invalidated": True,
            },
        )


def _reject_multiframe(im: Any, label: str | Path) -> None:
    if str(getattr(im, "format", "") or "").upper() == "MPO":
        return
    frames = int(getattr(im, "n_frames", 1) or 1)
    if frames > 1 or bool(getattr(im, "is_animated", False)):
        raise ValueError(f"Animated or multi-page image ({frames} frames) is not supported: {label}")


def _u16_samples_to_l_and_alpha(image_mod: Any, work: Any) -> tuple[Any, Any | None]:
    """Scale unsigned 16-bit samples across ``I;16*`` and ``I`` (0..65535) to ``L`` + optional ``tRNS`` mask."""
    mode = work.mode
    if mode == "I":
        lo, hi = work.getextrema()
        if lo < 0 or hi > 65535:
            raise ValueError(
                f"Unsupported high-dynamic-range mode 'I' (range {lo}..{hi}); expected 0..65535."
            )
        vals = array("i")
        vals.frombytes(work.tobytes())
        scaled_bytes = bytes(min(255, max(0, v // 257)) for v in vals)
        trns = work.info.get("transparency")
        alpha_mask = (
            image_mod.frombytes("L", work.size, bytes(0 if v == trns else 255 for v in vals))
            if isinstance(trns, int)
            else None
        )
        return image_mod.frombytes("L", work.size, scaled_bytes), alpha_mask

    raw_bytes = work.tobytes()
    vals_u16 = array("H")
    vals_u16.frombytes(raw_bytes)
    needs_swap = (
        (mode == "I;16B" and sys.byteorder == "little")
        or (mode in {"I;16L", "I;16"} and sys.byteorder == "big")
    )
    if needs_swap:
        vals_u16.byteswap()
    scaled_bytes = bytes(v // 257 for v in vals_u16)
    trns = work.info.get("transparency")
    alpha_mask = (
        image_mod.frombytes("L", work.size, bytes(0 if v == trns else 255 for v in vals_u16))
        if isinstance(trns, int)
        else None
    )
    return image_mod.frombytes("L", work.size, scaled_bytes), alpha_mask


def _extract_color_and_alpha(image_mod: Any, work: Any) -> tuple[Any, Any | None, bytes | None]:
    """Separate color channels (preserving gray/CMYK/RGB for ICC) from any alpha or ``tRNS`` mask."""
    icc_bytes = work.info.get("icc_profile")
    trns = work.info.get("transparency")
    mode = work.mode

    if mode == "F":
        raise ValueError("Unsupported high-dynamic-range mode 'F'; convert to 8-bit or 16-bit first.")

    if mode in _U16_MODES or mode == "I":
        l_img, alpha_mask = _u16_samples_to_l_and_alpha(image_mod, work)
        return l_img, alpha_mask, icc_bytes

    if mode == "La":
        work = work.convert("LA")
        mode = "LA"
    elif mode == "RGBa":
        work = work.convert("RGBA")
        mode = "RGBA"

    if mode == "P":
        pal = getattr(work, "palette", None)
        pal_has_alpha = pal is not None and str(getattr(pal, "mode", "")) == "RGBA"
        expanded = work.convert("RGBA" if (trns is not None or pal_has_alpha) else "RGB")
        if expanded.mode == "RGBA":
            return expanded.convert("RGB"), expanded.getchannel("A"), icc_bytes
        return expanded, None, icc_bytes

    if mode in {"RGBA", "LA", "PA"}:
        if mode == "PA":
            work = work.convert("RGBA")
        alpha = work.getchannel("A")
        color = work.convert("L") if work.mode == "LA" else work.convert("RGB")
        return color, alpha, icc_bytes

    if trns is not None:
        rgba = work.convert("RGBA")
        color = work.convert("L") if mode == "L" else rgba.convert("RGB")
        return color, rgba.getchannel("A"), icc_bytes

    if mode == "1":
        return work.convert("L"), None, icc_bytes

    return work.copy(), None, icc_bytes


def _apply_icc_to_srgb(color: Any, icc_bytes: bytes | None) -> Any:
    """Convert color image to sRGB RGB while preserving its native color space into ImageCms."""
    if not icc_bytes:
        return color.convert("RGB") if color.mode != "RGB" else color
    cms = _try_import_image_cms()
    if cms is None:
        return color.convert("RGB") if color.mode != "RGB" else color
    try:
        src_profile = cms.ImageCmsProfile(io.BytesIO(icc_bytes))
        dst_profile = cms.createProfile("sRGB")
        return cms.profileToProfile(color, src_profile, dst_profile, outputMode="RGB")
    except (OSError, ValueError, RuntimeError, cms.PyCMSError):
        return color.convert("RGB") if color.mode != "RGB" else color


def _apply_geometry(
    work: Any,
    image_ops_mod: Any,
    resample: Any,
    *,
    fit_size: tuple[int, int] | None,
    max_side: int | None,
) -> Any:
    """Resize/crop without allocating huge intermediates on extreme aspect ratios."""
    if fit_size is not None:
        work = image_ops_mod.fit(work, fit_size, method=resample, centering=(0.5, 0.5))
    elif max_side is not None and max(work.width, work.height) > max_side:
        work.thumbnail((max_side, max_side), resample)
    if work.width > MAX_WEBP_DIMENSION or work.height > MAX_WEBP_DIMENSION:
        raise ValueError(
            f"Output dimensions {work.width}x{work.height} exceed WebP limit "
            f"({MAX_WEBP_DIMENSION}px per side); pass --max-side or --fit."
        )
    return work


def _prepare_image(
    im: Any,
    *,
    fit_size: tuple[int, int] | None = None,
    max_side: int | None = None,
) -> Any:
    """Apply EXIF orientation, normalize color/alpha with ICC conversion, and resize/crop."""
    image_mod, image_ops_mod = _require_pillow()
    resample = getattr(image_mod, "Resampling", image_mod).LANCZOS

    oriented = image_ops_mod.exif_transpose(im)
    color, alpha, icc_bytes = _extract_color_and_alpha(image_mod, oriented)
    rgb = _apply_icc_to_srgb(color, icc_bytes)
    if alpha is not None:
        rgb.putalpha(alpha)
    return _apply_geometry(rgb, image_ops_mod, resample, fit_size=fit_size, max_side=max_side)


def _cache_matches(
    dest: Path,
    *,
    params_key: str,
    src_path: Path,
    src_stat: os.stat_result,
) -> bool:
    try:
        dest_stat = dest.stat()
        if not dest.is_file() or dest_stat.st_size == 0:
            return False
    except OSError:
        return False
    sidecar = _read_sidecar(dest)
    if not _is_owned_sidecar(sidecar) or sidecar is None:
        return False
    if not (
        sidecar.get("pipeline_version") == _PIPELINE_VERSION
        and sidecar.get("params_key") == params_key
        and sidecar.get("source_path_sha256") == _source_path_hash(src_path)
        and sidecar.get("source_size") == int(src_stat.st_size)
        and sidecar.get("source_mtime_ns") == int(src_stat.st_mtime_ns)
        and sidecar.get("dest_size") == int(dest_stat.st_size)
    ):
        return False
    expected_digest = sidecar.get("dest_sha256")
    if not isinstance(expected_digest, str) or len(expected_digest) != 64:
        return False
    try:
        return _sha256_file(dest) == expected_digest
    except OSError:
        return False


def _ensure_overwrite_allowed(src_path: Path, dest_path: Path, *, force: bool) -> None:
    if force or not dest_path.is_file():
        return
    if src_path.resolve() == dest_path.resolve():
        return
    if not _is_owned_sidecar(_read_sidecar(dest_path)):
        raise ValueError(
            f"Refusing to overwrite existing {dest_path} (no optimizer sidecar found); "
            "specify --out or pass --force."
        )


def _save_pil_webp_with_meta(
    im: Any,
    dest: Path,
    *,
    quality: int,
    method: int,
    fit_size: tuple[int, int] | None,
    max_side: int | None,
) -> tuple[int, int, int, str]:
    encode_params_key(quality=quality, method=method, fit_size=fit_size, max_side=max_side)
    _reject_multiframe(im, dest)
    if dest.suffix.lower() != ".webp":
        raise ValueError(f"Destination must have a .webp suffix, got {dest!r}.")
    dest.parent.mkdir(parents=True, exist_ok=True)
    prepared = _prepare_image(im, fit_size=fit_size, max_side=max_side)
    out_w, out_h = prepared.size

    def _encode(tmp_path: Path) -> tuple[int, str]:
        prepared.save(tmp_path, format="WEBP", quality=quality, method=method, exact=False)
        return int(tmp_path.stat().st_size), _sha256_file(tmp_path)

    dest_size, dest_sha256 = _atomic_write(
        dest,
        f".{dest.stem}.",
        ".webp.tmp",
        _encode,
        before_replace=lambda: _mark_sidecar_invalid(dest),
    )
    return out_w, out_h, dest_size, dest_sha256


def save_pil_webp(
    im: Any,
    dest: str | Path,
    *,
    quality: int = DEFAULT_WEBP_QUALITY,
    method: int = DEFAULT_WEBP_METHOD,
    fit_size: tuple[int, int] | None = None,
    max_side: int | None = None,
) -> Path:
    """Save a PIL Image atomically as stripped sRGB WebP and return its destination path."""
    out_path = Path(dest)
    _save_pil_webp_with_meta(
        im,
        out_path,
        quality=quality,
        method=method,
        fit_size=fit_size,
        max_side=max_side,
    )
    return out_path


def convert_file_to_webp(
    src: str | Path,
    dest: str | Path | None = None,
    *,
    quality: int = DEFAULT_WEBP_QUALITY,
    method: int = DEFAULT_WEBP_METHOD,
    fit_size: tuple[int, int] | None = None,
    max_side: int | None = None,
    force: bool = False,
    allow_in_place: bool = False,
) -> dict[str, Any]:
    """Convert one image file to WebP, skipping only if source identity and destination digest match."""
    image_mod, _ = _require_pillow()
    src_path = Path(src)
    if not src_path.is_file():
        raise FileNotFoundError(f"Input image not found: {src_path}")
    dest_path = Path(dest) if dest is not None else src_path.with_suffix(".webp")
    if dest_path.suffix.lower() != ".webp":
        raise ValueError(f"Destination must have a .webp suffix, got {dest_path!r}.")
    same_path = src_path.resolve() == dest_path.resolve()
    if same_path and not allow_in_place:
        raise ValueError(
            f"Refusing in-place WebP re-encode of {src_path}; "
            "specify a different --out destination or pass allow_in_place=True."
        )
    if dest is None:
        _ensure_overwrite_allowed(src_path, dest_path, force=force)
    params_key = encode_params_key(
        quality=quality,
        method=method,
        fit_size=fit_size,
        max_side=max_side,
    )
    src_stat = src_path.stat()
    src_bytes = int(src_stat.st_size)

    if (
        not force
        and not same_path
        and _cache_matches(dest_path, params_key=params_key, src_path=src_path, src_stat=src_stat)
    ):
        return {
            "status": "skipped",
            "src": str(src_path),
            "dest": str(dest_path),
            "src_bytes": src_bytes,
            "dest_bytes": dest_path.stat().st_size,
            "width": None,
            "height": None,
            "params_key": params_key,
        }

    with image_mod.open(src_path) as im:
        _reject_multiframe(im, src_path)
        out_w, out_h, dest_size, dest_sha256 = _save_pil_webp_with_meta(
            im,
            dest_path,
            quality=quality,
            method=method,
            fit_size=fit_size,
            max_side=max_side,
        )
    _write_sidecar(
        dest_path,
        params_key=params_key,
        source_path=src_path,
        source_stat=src_stat,
        dest_size=dest_size,
        dest_sha256=dest_sha256,
    )
    return {
        "status": "converted",
        "src": str(src_path),
        "dest": str(dest_path),
        "src_bytes": src_bytes,
        "dest_bytes": dest_size,
        "width": out_w,
        "height": out_h,
        "params_key": params_key,
    }


def _resolve_single_file_dest(input_path: Path, out_path: Path | None) -> Path:
    if out_path is None:
        return input_path.with_suffix(".webp")
    if out_path.is_dir():
        return out_path / f"{input_path.stem}.webp"
    if out_path.suffix.lower() == ".webp":
        return out_path
    if out_path.suffix.lower() in SUPPORTED_IMAGE_EXTS:
        raise ValueError(
            f"Single-file output must end with .webp or be a directory, got {out_path!r}."
        )
    return out_path / f"{input_path.stem}.webp"


def _validate_job_graph(jobs: list[tuple[Path, Path]]) -> None:
    """Reject any job whose destination collides with another job's source or destination."""
    src_keys = {os.path.normcase(str(src.resolve())) for src, _ in jobs}
    seen_dests: dict[str, Path] = {}
    for src, dest in jobs:
        src_key = os.path.normcase(str(src.resolve()))
        dest_key = os.path.normcase(str(dest.resolve()))
        if dest_key in src_keys and dest_key != src_key:
            raise ValueError(
                f"Overlapping input/output path: destination {dest} would overwrite source {src}'s sibling input."
            )
        if dest_key in seen_dests:
            raise ValueError(
                f"Duplicate WebP destination {dest}: conflicting sources "
                f"{seen_dests[dest_key]} and {src}."
            )
        seen_dests[dest_key] = src


def collect_optimization_jobs(
    input_path: Path,
    out_path: Path | None = None,
    *,
    recursive: bool = False,
    force: bool = False,
) -> list[tuple[Path, Path]]:
    """Build ``(src, dest)`` pairs for a file or directory, rejecting collisions and overlaps."""
    if input_path.is_file():
        dest = _resolve_single_file_dest(input_path, out_path)
        if out_path is None:
            _ensure_overwrite_allowed(input_path, dest, force=force)
        return [(input_path, dest)]

    if not input_path.is_dir():
        raise FileNotFoundError(f"Input path does not exist: {input_path}")

    if out_path is not None and out_path.suffix.lower() == ".webp" and not out_path.is_dir():
        raise ValueError(
            f"Directory output path must be a directory, not a .webp file: {out_path!r}."
        )

    in_resolved = input_path.resolve()
    out_resolved = out_path.resolve() if out_path is not None else None
    exclude_out_tree = bool(
        out_resolved is not None and out_resolved != in_resolved and out_resolved.is_relative_to(in_resolved)
    )

    pattern = input_path.rglob("*") if recursive else input_path.iterdir()
    files = sorted(p for p in pattern if p.is_file() and p.suffix.lower() in SUPPORTED_IMAGE_EXTS)
    jobs: list[tuple[Path, Path]] = []
    for src in files:
        src_resolved = src.resolve()
        if exclude_out_tree and out_resolved is not None and src_resolved.is_relative_to(out_resolved):
            continue
        rel = src.relative_to(input_path)
        dest = src.with_suffix(".webp") if out_path is None else (out_path / rel).with_suffix(".webp")
        dest_resolved = dest.resolve()
        if out_resolved is not None and not dest_resolved.is_relative_to(out_resolved):
            raise ValueError(
                f"Output path escapes output directory via symlink: {dest} -> {dest_resolved}"
            )
        if src_resolved == dest_resolved:
            continue
        if out_path is None:
            _ensure_overwrite_allowed(src, dest, force=force)
        jobs.append((src, dest))

    _validate_job_graph(jobs)
    return jobs


def optimize_images_to_webp(
    input_path: str | Path,
    out_path: str | Path | None = None,
    *,
    recursive: bool = False,
    quality: int = DEFAULT_WEBP_QUALITY,
    method: int = DEFAULT_WEBP_METHOD,
    fit_size: tuple[int, int] | None = None,
    max_side: int | None = None,
    force: bool = False,
    workers: int | None = None,
) -> dict[str, Any]:
    """Convert a single image or directory of images to WebP in parallel."""
    _require_pillow()
    encode_params_key(quality=quality, method=method, fit_size=fit_size, max_side=max_side)
    worker_count = default_worker_count() if workers is None else int(workers)
    if worker_count < 1:
        raise ValueError(f"workers must be >= 1, got {worker_count}.")

    src_root = Path(input_path)
    dest_root = Path(out_path) if out_path is not None else None
    jobs = collect_optimization_jobs(src_root, dest_root, recursive=recursive, force=force)

    results: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    with ThreadPoolExecutor(max_workers=worker_count) as pool:
        futs = {
            pool.submit(
                convert_file_to_webp,
                src,
                dest,
                quality=quality,
                method=method,
                fit_size=fit_size,
                max_side=max_side,
                force=force,
            ): (src, dest)
            for src, dest in jobs
        }
        for fut in as_completed(futs):
            src, dest = futs[fut]
            try:
                results.append(fut.result())
            except Exception as exc:  # noqa: BLE001 - isolate per-file failures (e.g. DecompressionBombError)
                errors.append(
                    {
                        "src": str(src),
                        "dest": str(dest),
                        "error_type": type(exc).__name__,
                        "error": str(exc),
                    }
                )

    results.sort(key=lambda item: item["src"])
    errors.sort(key=lambda item: item["src"])
    converted = sum(1 for r in results if r["status"] == "converted")
    skipped = sum(1 for r in results if r["status"] == "skipped")
    src_total = sum(int(r["src_bytes"]) for r in results)
    dest_total = sum(int(r["dest_bytes"]) for r in results)
    saved_bytes = src_total - dest_total
    saved_pct = (100.0 * saved_bytes / src_total) if src_total > 0 else 0.0

    return {
        "ok": len(errors) == 0,
        "total": len(jobs),
        "converted": converted,
        "skipped": skipped,
        "failed": len(errors),
        "src_bytes": src_total,
        "dest_bytes": dest_total,
        "saved_bytes": saved_bytes,
        "saved_pct": round(saved_pct, 1),
        "quality": int(quality),
        "method": int(method),
        "fit_size": list(fit_size) if fit_size is not None else None,
        "max_side": int(max_side) if max_side is not None else None,
        "results": results,
        "errors": errors,
    }
