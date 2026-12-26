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
import json
import os
import tempfile
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

SUPPORTED_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff", ".webp"})
DEFAULT_WEBP_QUALITY = 82
DEFAULT_WEBP_METHOD = 4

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


def _read_sidecar_params_key(dest: Path) -> str | None:
    sidecar = _params_sidecar_path(dest)
    try:
        with sidecar.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        val = data.get("params_key") if isinstance(data, dict) else None
        return val if isinstance(val, str) else None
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
    """Write via a sibling temp file and atomically replace ``dest``."""
    fd, tmp_name = tempfile.mkstemp(prefix=prefix, suffix=suffix, dir=dest.parent)
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        writer(tmp_path)
        _replace_with_retry(tmp_path, dest)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


def _write_sidecar_params_key(dest: Path, params_key: str) -> None:
    sidecar = _params_sidecar_path(dest)

    def _write(tmp_path: Path) -> None:
        with tmp_path.open("w", encoding="utf-8") as fh:
            json.dump({"params_key": params_key}, fh, separators=(",", ":"))
            fh.flush()
            os.fsync(fh.fileno())

    _atomic_write(sidecar, f".{dest.stem}.", ".meta.tmp", _write)


def _prepare_image(
    im: Any,
    *,
    fit_size: tuple[int, int] | None = None,
    max_side: int | None = None,
) -> Any:
    """Apply EXIF orientation, normalize color mode, and optionally crop/resize."""
    image_mod, image_ops_mod = _require_pillow()
    resample = getattr(image_mod, "Resampling", image_mod).LANCZOS

    work = image_ops_mod.exif_transpose(im)
    has_alpha = work.mode in {"RGBA", "LA"} or (work.mode == "P" and "transparency" in work.info)
    target_mode = "RGBA" if has_alpha else "RGB"
    if work.mode != target_mode:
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


def _is_up_to_date(src: Path, dest: Path) -> bool:
    try:
        if not dest.is_file() or dest.stat().st_size == 0:
            return False
        return dest.stat().st_mtime >= src.stat().st_mtime
    except OSError:
        return False


def save_pil_webp(
    im: Any,
    dest: str | Path,
    *,
    quality: int = DEFAULT_WEBP_QUALITY,
    method: int = DEFAULT_WEBP_METHOD,
    fit_size: tuple[int, int] | None = None,
    max_side: int | None = None,
) -> Path:
    """Save a PIL Image atomically as stripped WebP and return its destination path."""
    encode_params_key(quality=quality, method=method, fit_size=fit_size, max_side=max_side)
    out_path = Path(dest)
    if out_path.suffix.lower() != ".webp":
        raise ValueError(f"Destination must have a .webp suffix, got {out_path!r}.")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    prepared = _prepare_image(im, fit_size=fit_size, max_side=max_side)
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
    """Convert one image file to WebP, skipping only if fresh and params match."""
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
    src_bytes = src_path.stat().st_size

    if (
        not force
        and not same_path
        and _is_up_to_date(src_path, dest_path)
        and _read_sidecar_params_key(dest_path) == params_key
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
        save_pil_webp(
            im,
            dest_path,
            quality=quality,
            method=method,
            fit_size=fit_size,
            max_side=max_side,
        )
    _write_sidecar_params_key(dest_path, params_key)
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
) -> list[tuple[Path, Path]]:
    """Build ``(src, dest)`` pairs for a file or directory, rejecting destination collisions."""
    if input_path.is_file():
        if out_path is None:
            dest = input_path.with_suffix(".webp")
        elif out_path.suffix.lower() == ".webp":
            dest = out_path
        else:
            dest = out_path / f"{input_path.stem}.webp"
        return [(input_path, dest)]

    if not input_path.is_dir():
        raise FileNotFoundError(f"Input path does not exist: {input_path}")

    pattern = input_path.rglob("*") if recursive else input_path.iterdir()
    files = sorted(p for p in pattern if p.is_file() and p.suffix.lower() in SUPPORTED_IMAGE_EXTS)
    jobs: list[tuple[Path, Path]] = []
    seen_dests: dict[str, Path] = {}
    for src in files:
        rel = src.relative_to(input_path)
        dest = src.with_suffix(".webp") if out_path is None else (out_path / rel).with_suffix(".webp")
        dest_key = os.path.normcase(str(dest.resolve()))
        if dest_key in seen_dests:
            raise ValueError(
                f"Duplicate WebP destination {dest}: conflicting sources "
                f"{seen_dests[dest_key]} and {src}."
            )
        seen_dests[dest_key] = src
        if src.resolve() == dest.resolve():
            continue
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
    jobs = collect_optimization_jobs(src_root, dest_root, recursive=recursive)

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
            except (OSError, ValueError, RuntimeError) as exc:
                errors.append({"src": str(src), "dest": str(dest), "error": str(exc)})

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
