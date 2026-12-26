"""Tests for generic WebP image optimization (library + CLI)."""

from __future__ import annotations

import builtins
import json
import os
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from local_artifacts import media_optimize
from local_artifacts.mcp_client.cli import main as cli_main


def _make_image(
    path: Path,
    size: tuple[int, int] = (200, 120),
    *,
    mode: str = "RGB",
    color: tuple[int, ...] = (40, 140, 220),
    fmt: str | None = None,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    im = Image.new(mode, size, color)
    im.save(path, format=fmt)
    return path


def test_single_png_to_webp_and_magic_bytes(tmp_path: Path) -> None:
    src = _make_image(tmp_path / "photo.png", (320, 240))
    dest = tmp_path / "out" / "photo.webp"

    res = media_optimize.convert_file_to_webp(src, dest, quality=80, method=4)
    assert res["status"] == "converted"
    assert res["width"] == 320
    assert res["height"] == 240
    assert res["dest_bytes"] > 0
    raw = dest.read_bytes()
    assert raw[:4] == b"RIFF" and raw[8:12] == b"WEBP"


def test_exif_orientation_transposed_and_alpha_preserved(tmp_path: Path) -> None:
    # JPEG with EXIF Orientation=6 (Rotate 90 CW): 160x80 raw becomes 80x160 after transpose
    jpg = tmp_path / "rotated.jpg"
    im = Image.new("RGB", (160, 80), (200, 30, 30))
    exif = im.getexif()
    exif[0x0112] = 6
    im.save(jpg, format="JPEG", exif=exif)
    out_rot = tmp_path / "rotated.webp"
    res = media_optimize.convert_file_to_webp(jpg, out_rot)
    assert res["width"] == 80 and res["height"] == 160
    with Image.open(out_rot) as webp_im:
        assert len(webp_im.getexif()) == 0

    # RGBA PNG keeps alpha channel in WebP
    rgba_src = _make_image(tmp_path / "badge.png", (64, 64), mode="RGBA", color=(10, 20, 30, 128))
    rgba_dest = tmp_path / "badge.webp"
    media_optimize.convert_file_to_webp(rgba_src, rgba_dest)
    with Image.open(rgba_dest) as alpha_im:
        assert alpha_im.mode == "RGBA"


def test_fit_crop_and_max_side_no_upscale(tmp_path: Path) -> None:
    src = _make_image(tmp_path / "wide.png", (400, 200))
    fit_dest = tmp_path / "wide_fit.webp"
    res_fit = media_optimize.convert_file_to_webp(src, fit_dest, fit_size=(120, 180))
    assert res_fit["width"] == 120 and res_fit["height"] == 180

    # Larger image shrinks down to max_side
    big_dest = tmp_path / "wide_max.webp"
    res_big = media_optimize.convert_file_to_webp(src, big_dest, max_side=200)
    assert res_big["width"] == 200 and res_big["height"] == 100

    # Smaller image is NOT upscaled
    small_src = _make_image(tmp_path / "tiny.png", (60, 40))
    small_dest = tmp_path / "tiny_max.webp"
    res_small = media_optimize.convert_file_to_webp(small_src, small_dest, max_side=500)
    assert res_small["width"] == 60 and res_small["height"] == 40


def test_parameter_validation(tmp_path: Path) -> None:
    src = _make_image(tmp_path / "p.png")
    with pytest.raises(ValueError, match="not both"):
        media_optimize.encode_params_key(quality=82, method=4, fit_size=(100, 100), max_side=100)
    with pytest.raises(ValueError, match="quality"):
        media_optimize.encode_params_key(quality=0, method=4)
    with pytest.raises(ValueError, match="method"):
        media_optimize.encode_params_key(quality=82, method=7)
    with pytest.raises(ValueError, match="WxH"):
        media_optimize.parse_fit_size("1200")
    with pytest.raises(ValueError, match="positive"):
        media_optimize.parse_fit_size("0x100")
    with pytest.raises(ValueError, match="positive integers"):
        media_optimize.parse_fit_size("axb")
    with pytest.raises(ValueError, match="workers"):
        media_optimize.optimize_images_to_webp(src, workers=0)


def test_incremental_skip_param_change_and_force(tmp_path: Path) -> None:
    src = _make_image(tmp_path / "cache.png", (180, 120))
    dest = tmp_path / "cache.webp"

    first = media_optimize.convert_file_to_webp(src, dest, quality=82)
    assert first["status"] == "converted"

    second = media_optimize.convert_file_to_webp(src, dest, quality=82)
    assert second["status"] == "skipped"

    # Changing quality invalidates sidecar cache
    third = media_optimize.convert_file_to_webp(src, dest, quality=60)
    assert third["status"] == "converted"

    # Force bypasses cache
    fourth = media_optimize.convert_file_to_webp(src, dest, quality=60, force=True)
    assert fourth["status"] == "converted"

    # Newer source timestamp triggers re-encode
    future = dest.stat().st_mtime + 10
    os.utime(src, (future, future))
    fifth = media_optimize.convert_file_to_webp(src, dest, quality=60)
    assert fifth["status"] == "converted"


def test_in_place_guard_and_directory_modes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    single_webp = _make_image(tmp_path / "existing.webp", (80, 80), fmt="WEBP")
    with pytest.raises(ValueError, match="in-place"):
        media_optimize.convert_file_to_webp(single_webp)

    rc = cli_main(["optimize-media", str(single_webp), "--json"])
    assert rc == 1
    err_payload = json.loads(capsys.readouterr().out)
    assert err_payload["ok"] is False
    assert err_payload["failed"] == 1
    assert "in-place" in err_payload["errors"][0]["error"]

    allowed = media_optimize.convert_file_to_webp(single_webp, allow_in_place=True, quality=75)
    assert allowed["status"] == "converted"

    # Directory mode without --out skips existing .webp files cleanly
    in_dir = tmp_path / "dir_in"
    _make_image(in_dir / "a.png", (64, 64))
    _make_image(in_dir / "keep.webp", (64, 64), fmt="WEBP")
    _make_image(in_dir / "sub" / "nested.jpg", (64, 64), fmt="JPEG")

    jobs_flat = media_optimize.collect_optimization_jobs(in_dir, None, recursive=False)
    assert [src.name for src, _ in jobs_flat] == ["a.png"]

    out_dir = tmp_path / "dir_out"
    summary = media_optimize.optimize_images_to_webp(in_dir, out_dir, recursive=True, workers=2)
    assert summary["ok"] is True
    assert summary["total"] == 3
    assert summary["converted"] == 3
    assert (out_dir / "sub" / "nested.webp").is_file()

    # Duplicate stem collision (dup.png + dup.jpg -> dup.webp) raises ValueError
    dup_dir = tmp_path / "dups"
    _make_image(dup_dir / "dup.png")
    _make_image(dup_dir / "dup.jpg", fmt="JPEG")
    with pytest.raises(ValueError, match="Duplicate WebP destination"):
        media_optimize.collect_optimization_jobs(dup_dir, tmp_path / "dup_out")


def test_cli_json_text_and_corrupt_file_exit_code(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    in_dir = tmp_path / "cli_in"
    out_dir = tmp_path / "cli_out"
    _make_image(in_dir / "ok.png", (120, 90))

    rc_json = cli_main(
        ["optimize-media", str(in_dir), "--out", str(out_dir), "--fit", "80x80", "--json"]
    )
    assert rc_json == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["converted"] == 1
    assert payload["fit_size"] == [80, 80]

    # Re-run text mode -> skipped
    rc_txt = cli_main(
        ["optimize-media", str(in_dir), "--out", str(out_dir), "--fit", "80x80"]
    )
    assert rc_txt == 0
    out_txt = capsys.readouterr().out
    assert "0 converted, 1 skipped, 0 failed" in out_txt

    # Corrupt file produces failed count and exit code 1
    bad = in_dir / "corrupt.png"
    bad.write_bytes(b"not a real image")
    rc_bad = cli_main(
        ["optimize-media", str(in_dir), "--out", str(out_dir), "--fit", "80x80", "--json"]
    )
    assert rc_bad == 1
    bad_payload = json.loads(capsys.readouterr().out)
    assert bad_payload["ok"] is False
    assert bad_payload["failed"] == 1
    assert bad_payload["skipped"] == 1


def test_missing_pillow_raises_actionable_error(monkeypatch: pytest.MonkeyPatch) -> None:
    real_import = builtins.__import__

    def fake_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "PIL" or name.startswith("PIL."):
            raise ImportError("No module named 'PIL'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    with pytest.raises(RuntimeError, match=r"local-artifacts\[media\]"):
        media_optimize._require_pillow()
