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
import io
import json
import os
import stat
import tempfile
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

SUPPORTED_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff", ".webp"})
DEFAULT_WEBP_QUALITY = 82
DEFAULT_WEBP_METHOD = 4

_ALPHA_MODES = frozenset({"RGBA", "LA", "PA", "La", "RGBa"})
_U16_MODES = frozenset({"I;16", "I;16L", "I;16B", "I;16N"})
_UNSUPPORTED_HDR_MODES = frozenset({"I", "F"})

_MISSING_PILLOW_MSG = (
    "Pillow is required for WebP image optimization. "
    "Install it with: pip install 'local-artifacts[media]' (or pip install Pillow)."
)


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


def _replace_with_retry(src: Path, dest: Path, *, attempts: int = 5) -> None:
    """Atomically replace ``dest`` with ``src``, retrying transient Windows locks."""
    for attempt in range(attempts):
        try:
            os.replace(src, dest)
            return
        except OSError as exc:
            if attempt < attempts - 1 and (
                isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in (5, 32)
            ):
                time.sleep(0.05 * (2**attempt))
                continue
            raise


def _atomic_write(dest: Path, prefix: str, suffix: str, writer: Callable[[Path], None]) -> None:
    """Write via a sibling temp file, apply safe POSIX mode, and atomically replace ``dest``."""
    fd, tmp_name = tempfile.mkstemp(prefix=prefix, suffix=suffix, dir=dest.parent)
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        writer(tmp_path)
        if os.name != "nt":
            mode = 0o644
            with contextlib.suppress(OSError):
                if dest.exists():
                    mode = stat.S_IMODE(dest.stat().st_mode)
            with contextlib.suppress(OSError):
                os.chmod(tmp_path, mode)
        _replace_with_retry(tmp_path, dest)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


def _write_sidecar(
    dest: Path,
    *,
    params_key: str,
    source_path: Path,
    source_stat: os.stat_result,
) -> None:
    sidecar = _params_sidecar_path(dest)
    payload = {
        "params_key": params_key,
        "source_path": os.path.normcase(str(source_path.resolve())),
        "source_size": int(source_stat.st_size),
        "source_mtime_ns": int(source_stat.st_mtime_ns),
    }

    def _write(tmp_path: Path) -> None:
        with tmp_path.open("w", encoding="utf-8") as fh:
            json.dump(payload, fh, separators=(",", ":"))
            fh.flush()
            os.fsync(fh.fileno())

    _atomic_write(sidecar, f".{dest.stem}.", ".meta.tmp", _write)


def _reject_multiframe(im: Any, label: str | Path) -> None:
    frames = int(getattr(im, "n_frames", 1) or 1)
    if frames > 1 or bool(getattr(im, "is_animated", False)):
        raise ValueError(f"Animated or multi-page image ({frames} frames) is not supported: {label}")


def _convert_icc_to_srgb(work: Any, *, target_mode: str) -> Any | None:
    """Convert an image with an embedded ICC profile to sRGB if ImageCms is available."""
    icc_bytes = work.info.get("icc_profile")
    if not icc_bytes:
        return None
    cms = _try_import_image_cms()
    if cms is None:
        return None
    try:
        src_profile = cms.ImageCmsProfile(io.BytesIO(icc_bytes))
        dst_profile = cms.createProfile("sRGB")
        # CMYK -> RGBA is unsupported directly by ImageCms; go through RGB then add alpha if needed.
        cms_mode = "RGB" if work.mode == "CMYK" else target_mode
        converted = cms.profileToProfile(work, src_profile, dst_profile, outputMode=cms_mode)
        if converted.mode != target_mode:
            converted = converted.convert(target_mode)
        return converted
    except (OSError, ValueError, RuntimeError):
        return None


def _prepare_image(
    im: Any,
    *,
    fit_size: tuple[int, int] | None = None,
    max_side: int | None = None,
) -> Any:
    """Apply EXIF orientation, scale/color-convert to sRGB, preserve alpha, and crop/resize."""
    image_mod, image_ops_mod = _require_pillow()
    resample = getattr(image_mod, "Resampling", image_mod).LANCZOS

    work = image_ops_mod.exif_transpose(im)
    if work.mode in _UNSUPPORTED_HDR_MODES:
        raise ValueError(
            f"Unsupported high-dynamic-range mode {work.mode!r}; convert to 8-bit or 16-bit first."
        )
    if work.mode in _U16_MODES:
        icc_kept = work.info.get("icc_profile")
        work = work.point(lambda v: v * (1.0 / 257.0)).convert("L")
        if icc_kept:
            work.info["icc_profile"] = icc_kept

    has_alpha = work.mode in _ALPHA_MODES or ("transparency" in work.info)
    target_mode = "RGBA" if has_alpha else "RGB"
    cms_converted = _convert_icc_to_srgb(work, target_mode=target_mode)
    if cms_converted is not None:
        work = cms_converted
    elif work.mode != target_mode:
        work = work.convert(target_mode)
    elif work is im:
        work = work.copy()

    if fit_size is not None:
        tw, th = fit_size
        scale = max(tw / work.width, th / work.height)
        nw = max(tw, round(work.width * scale))
        nh = max(th, round(work.height * scale))
        work = work.resize((nw, nh), resample)
        left = (nw - tw) // 2
        top = (nh - th) // 2
        work = work.crop((left, top, left + tw, top + th))
    elif max_side is not None and max(work.width, work.height) > max_side:
        work.thumbnail((max_side, max_side), resample)

    return work


def _cache_matches(
    dest: Path,
    *,
    params_key: str,
    src_path: Path,
    src_stat: os.stat_result,
) -> bool:
    try:
        if not dest.is_file() or dest.stat().st_size == 0:
            return False
    except OSError:
        return False
    sidecar = _read_sidecar(dest)
    if sidecar is None:
        return False
    return (
        sidecar.get("params_key") == params_key
        and sidecar.get("source_path") == os.path.normcase(str(src_path.resolve()))
        and sidecar.get("source_size") == int(src_stat.st_size)
        and sidecar.get("source_mtime_ns") == int(src_stat.st_mtime_ns)
    )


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
    encode_params_key(quality=quality, method=method, fit_size=fit_size, max_side=max_side)
    _reject_multiframe(im, dest)
    out_path = Path(dest)
    if out_path.suffix.lower() != ".webp":
        raise ValueError(f"Destination must have a .webp suffix, got {out_path!r}.")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    prepared = _prepare_image(im, fit_size=fit_size, max_side=max_side)

    # Invalidate any existing sidecar before replacing pixels so an interruption never leaves stale metadata.
    with contextlib.suppress(OSError):
        _params_sidecar_path(out_path).unlink(missing_ok=True)

    _atomic_write(
        out_path,
        f".{out_path.stem}.",
        ".webp.tmp",
        lambda tmp_path: prepared.save(tmp_path, format="WEBP", quality=quality, method=method, exact=False),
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
    """Convert one image file to WebP, skipping only if source identity and params match."""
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
        save_pil_webp(
            im,
            dest_path,
            quality=quality,
            method=method,
            fit_size=fit_size,
            max_side=max_side,
        )
    _write_sidecar(dest_path, params_key=params_key, source_path=src_path, source_stat=src_stat)
    with image_mod.open(dest_path) as out_im:
        out_w, out_h = out_im.size

    return {
        "status": "converted",
        "src": str(src_path),
        "dest": str(dest_path),
        "src_bytes": src_bytes,
        "dest_bytes": dest_path.stat().st_size,
        "width": out_w,
        "height": out_h,
        "params_key": params_key,
    }


def collect_optimization_jobs(
    input_path: Path,
    out_path: Path | None = None,
    *,
    recursive: bool = False,
    force: bool = False,
) -> list[tuple[Path, Path]]:
    """Build ``(src, dest)`` pairs for a file or directory, preventing collisions and self-reingestion."""
    if input_path.is_file():
        if out_path is None:
            dest = input_path.with_suffix(".webp")
        elif out_path.suffix.lower() == ".webp":
            dest = out_path
        elif out_path.suffix.lower() in SUPPORTED_IMAGE_EXTS:
            raise ValueError(
                f"Single-file output must end with .webp or be a directory, got {out_path!r}."
            )
        else:
            dest = out_path / f"{input_path.stem}.webp"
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
    seen_dests: dict[str, Path] = {}
    for src in files:
        src_resolved = src.resolve()
        if exclude_out_tree and out_resolved is not None and src_resolved.is_relative_to(out_resolved):
            continue
        rel = src.relative_to(input_path)
        dest = src.with_suffix(".webp") if out_path is None else (out_path / rel).with_suffix(".webp")
        dest_resolved = dest.resolve()
        if src_resolved == dest_resolved:
            continue
        if out_path is None and dest.is_file() and not force and _read_sidecar(dest) is None:
            raise ValueError(
                f"Refusing to overwrite existing {dest} (no optimizer sidecar found); "
                "specify --out or pass --force."
            )
        dest_key = os.path.normcase(str(dest_resolved))
        if dest_key in seen_dests:
            raise ValueError(
                f"Duplicate WebP destination {dest}: conflicting sources "
                f"{seen_dests[dest_key]} and {src}."
            )
        seen_dests[dest_key] = src
        jobs.append((src, dest))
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
    worker_count = min(8, os.cpu_count() or 4) if workers is None else int(workers)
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
