"""CLI subcommand handler for ``local-artifacts optimize-media``."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable

from local_artifacts.media_optimize import (
    DEFAULT_WEBP_METHOD,
    DEFAULT_WEBP_QUALITY,
    default_worker_count,
    optimize_images_to_webp,
    parse_fit_size,
)


def _fmt_mb(num_bytes: int) -> str:
    return f"{num_bytes / (1024 * 1024):.2f} MB"


def cmd_optimize_media(args: argparse.Namespace, print_result: Callable[..., None]) -> int:
    """Convert a single image or directory of images to lightweight WebP files."""
    fit_size = parse_fit_size(args.fit)
    summary = optimize_images_to_webp(
        args.input,
        args.out,
        recursive=args.recursive,
        quality=args.quality,
        method=args.method,
        fit_size=fit_size,
        max_side=args.max_side,
        force=args.force,
        workers=args.workers,
    )
    if args.json:
        print_result(summary, as_json=True)
    else:
        print(
            f"WebP done: {summary['converted']} converted, {summary['skipped']} skipped, "
            f"{summary['failed']} failed | {_fmt_mb(summary['src_bytes'])} -> "
            f"{_fmt_mb(summary['dest_bytes'])} ({summary['saved_pct']:+.1f}% saved, "
            f"{_fmt_mb(summary['saved_bytes'])})"
        )
        for err in summary["errors"]:
            print(f"  ERROR {err['src']}: {err['error']}", file=sys.stderr)
    return 1 if summary["failed"] else 0


def register_media_subparser(sub: argparse._SubParsersAction[argparse.ArgumentParser], handler: Callable[[argparse.Namespace], int]) -> None:
    """Attach the ``optimize-media`` subparser to the main CLI parser."""
    p_opt = sub.add_parser(
        "optimize-media",
        help="Convert PNG/JPEG/BMP/TIFF/WebP images to lightweight WebP files.",
    )
    p_opt.add_argument("input", help="Input image file or directory.")
    p_opt.add_argument("--out", default=None, help="Output .webp file or directory (default: beside source).")
    p_opt.add_argument("-r", "--recursive", action="store_true", help="Scan subdirectories when input is a directory.")
    p_opt.add_argument("--quality", type=int, default=DEFAULT_WEBP_QUALITY, help=f"WebP quality 1..100 (default: {DEFAULT_WEBP_QUALITY}).")
    p_opt.add_argument("--method", type=int, default=DEFAULT_WEBP_METHOD, help=f"WebP compression effort 0..6 (default: {DEFAULT_WEBP_METHOD}).")
    p_opt.add_argument("--fit", default=None, help="Center-crop cover resize to WxH (e.g. 900x1583).")
    p_opt.add_argument("--max-side", type=int, default=None, help="Shrink longest edge to at most N px (no upscale).")
    p_opt.add_argument("--force", action="store_true", help="Re-encode cached images and permit replacing existing default outputs without an optimizer sidecar.")
    p_opt.add_argument("--workers", type=int, default=default_worker_count(), help="Parallel worker threads.")
    p_opt.add_argument("--json", action="store_true", help="Emit machine-readable JSON summary (exit 1 on per-file/validation errors; exit 2 on argparse errors).")
    p_opt.set_defaults(func=handler)
