"""Tests for generic WebP image optimization (library + CLI)."""

from __future__ import annotations

import builtins
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from PIL import Image, ImageCms

from local_artifacts import media_optimize
from local_artifacts.mcp_client.cli import main as cli_main


def _make_image(
    path: Path,
    size: tuple[int, int] = (200, 120),
    *,
    mode: str = "RGB",
    color: int | tuple[int, ...] = (40, 140, 220),
    fmt: str | None = None,
    **save_kwargs: Any,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    im = Image.new(mode, size, color)
    im.save(path, format=fmt, **save_kwargs)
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


def test_exif_orientation_alpha_and_trns_preserved(tmp_path: Path) -> None:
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

    # RGB PNG with tRNS color-key transparency preserves alpha
    trns_rgb = _make_image(
        tmp_path / "trns_rgb.png", (32, 32), mode="RGB", color=(10, 20, 30), transparency=(10, 20, 30)
    )
    trns_out = tmp_path / "trns_rgb.webp"
    media_optimize.convert_file_to_webp(trns_rgb, trns_out)
    with Image.open(trns_out) as trns_im:
        assert trns_im.mode == "RGBA"
        assert trns_im.getpixel((0, 0))[3] == 0

    # L PNG with tRNS color-key transparency preserves alpha
    trns_l = _make_image(tmp_path / "trns_l.png", (32, 32), mode="L", color=42, transparency=42)
    trns_l_out = tmp_path / "trns_l.webp"
    media_optimize.convert_file_to_webp(trns_l, trns_l_out)
    with Image.open(trns_l_out) as trns_l_im:
        assert trns_l_im.mode == "RGBA"
        assert trns_l_im.getpixel((0, 0))[3] == 0


def test_16bit_grayscale_scaling_hdr_rejection_icc_cmyk_and_multiframe(tmp_path: Path) -> None:
    # 16-bit grayscale scales 0..65535 -> 0..255 instead of clipping to 255
    g16 = Image.new("I;16", (4, 1))
    g16.putdata([0, 1000, 30000, 65535])
    g16_path = tmp_path / "depth16.png"
    g16.save(g16_path)
    g16_out = tmp_path / "depth16.webp"
    media_optimize.convert_file_to_webp(g16_path, g16_out, quality=100)
    with Image.open(g16_out) as out_g16:
        mid_px = out_g16.convert("L").getpixel((2, 0))
        assert 105 <= mid_px <= 130  # 30000 >> 8 == 117 (not clipped to 255)

    # Raw I and F modes fail clearly instead of clipping silently
    f_im = Image.new("F", (8, 8), 0.5)
    f_out = tmp_path / "hdr.webp"
    with pytest.raises(ValueError, match="high-dynamic-range"):
        media_optimize.save_pil_webp(f_im, f_out)

    # ICC profile is converted to sRGB and stripped
    srgb_bytes = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    icc_src = _make_image(tmp_path / "icc.png", (32, 32), mode="RGB", color=(120, 60, 200), icc_profile=srgb_bytes)
    icc_out = tmp_path / "icc.webp"
    media_optimize.convert_file_to_webp(icc_src, icc_out, quality=100)
    with Image.open(icc_out) as out_icc:
        assert "icc_profile" not in out_icc.info
        r, g, b = out_icc.getpixel((16, 16))
        assert abs(r - 120) <= 6 and abs(g - 60) <= 6 and abs(b - 200) <= 6

    # CMYK JPEG converts cleanly to RGB WebP
    cmyk_src = _make_image(tmp_path / "print.jpg", (32, 32), mode="CMYK", color=(0, 255, 255, 0), fmt="JPEG")
    cmyk_out = tmp_path / "print.webp"
    media_optimize.convert_file_to_webp(cmyk_src, cmyk_out)
    with Image.open(cmyk_out) as out_cmyk:
        assert out_cmyk.mode == "RGB"
        assert out_cmyk.getpixel((16, 16))[0] > 180

    # Animated multi-frame WebP is rejected cleanly instead of silently flattened
    f1 = Image.new("RGB", (16, 16), (255, 0, 0))
    f2 = Image.new("RGB", (16, 16), (0, 255, 0))
    anim_path = tmp_path / "anim.webp"
    f1.save(anim_path, format="WEBP", save_all=True, append_images=[f2], duration=100, loop=0)
    with pytest.raises(ValueError, match="Animated or multi-page"):
        media_optimize.convert_file_to_webp(anim_path, tmp_path / "anim_out.webp")


def test_fit_crop_and_max_side_no_upscale(tmp_path: Path) -> None:
    src = _make_image(tmp_path / "wide.png", (400, 200))
    fit_dest = tmp_path / "wide_fit.webp"
    res_fit = media_optimize.convert_file_to_webp(src, fit_dest, fit_size=(120, 180))
    assert res_fit["width"] == 120 and res_fit["height"] == 180

    big_dest = tmp_path / "wide_max.webp"
    res_big = media_optimize.convert_file_to_webp(src, big_dest, max_side=200)
    assert res_big["width"] == 200 and res_big["height"] == 100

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


def test_cache_source_identity_param_change_force_and_sidecar_invalidation(tmp_path: Path) -> None:
    src_a = _make_image(tmp_path / "a.png", (100, 80), color=(255, 0, 0))
    src_b = _make_image(tmp_path / "b.png", (100, 80), color=(0, 0, 255))
    dest = tmp_path / "shared.webp"

    assert media_optimize.convert_file_to_webp(src_a, dest, quality=82)["status"] == "converted"
    assert media_optimize.convert_file_to_webp(src_a, dest, quality=82)["status"] == "skipped"

    # Different source with older mtime targeting the same output MUST re-encode (no stale A pixels)
    old_t = dest.stat().st_mtime - 100
    os.utime(src_b, (old_t, old_t))
    assert media_optimize.convert_file_to_webp(src_b, dest, quality=82)["status"] == "converted"
    with Image.open(dest) as out_b:
        assert out_b.getpixel((50, 40))[2] > 200

    # Changing quality invalidates sidecar cache
    assert media_optimize.convert_file_to_webp(src_b, dest, quality=60)["status"] == "converted"
    # Force bypasses cache
    assert media_optimize.convert_file_to_webp(src_b, dest, quality=60, force=True)["status"] == "converted"

    # Replacing source content with identical size & older mtime still triggers if mtime_ns differs
    src_c = _make_image(tmp_path / "c.png", (100, 80), color=(0, 255, 0))
    assert media_optimize.convert_file_to_webp(src_c, dest, quality=60)["status"] == "converted"
    older_ns = src_c.stat().st_mtime - 50
    os.utime(src_c, (older_ns, older_ns))
    assert media_optimize.convert_file_to_webp(src_c, dest, quality=60)["status"] == "converted"

    # Calling save_pil_webp directly invalidates the sidecar so the next convert cannot falsely skip
    media_optimize.save_pil_webp(Image.new("RGB", (64, 64), (1, 2, 3)), dest, quality=60)
    assert not media_optimize._params_sidecar_path(dest).exists()
    assert media_optimize.convert_file_to_webp(src_c, dest, quality=60)["status"] == "converted"


def test_default_dir_rerun_user_webp_guard_nested_out_and_mismatched_out(tmp_path: Path) -> None:
    # Default directory mode (no --out) works cleanly on BOTH run 1 and run 2 (no self-collision)
    in_dir = tmp_path / "in_place_dir"
    _make_image(in_dir / "a.png", (64, 64))
    r1 = media_optimize.optimize_images_to_webp(in_dir)
    assert r1["ok"] is True and r1["converted"] == 1 and r1["skipped"] == 0
    r2 = media_optimize.optimize_images_to_webp(in_dir)
    assert r2["ok"] is True and r2["converted"] == 0 and r2["skipped"] == 1
    r3 = media_optimize.optimize_images_to_webp(in_dir, force=True)
    assert r3["ok"] is True and r3["converted"] == 1

    # User-owned same-stem .webp (no sidecar) is protected unless --out or --force is passed
    owned_dir = tmp_path / "owned"
    _make_image(owned_dir / "hero.png", (64, 64))
    _make_image(owned_dir / "hero.webp", (64, 64), fmt="WEBP")
    with pytest.raises(ValueError, match="no optimizer sidecar"):
        media_optimize.collect_optimization_jobs(owned_dir, None)
    assert len(media_optimize.collect_optimization_jobs(owned_dir, None, force=True)) == 1

    # Nested --out inside input with -r excludes the output subtree on reruns
    nest_dir = tmp_path / "nested_root"
    _make_image(nest_dir / "photo.png", (64, 64))
    nest_out = nest_dir / "webp"
    nr1 = media_optimize.optimize_images_to_webp(nest_dir, nest_out, recursive=True)
    assert nr1["converted"] == 1 and nr1["total"] == 1
    nr2 = media_optimize.optimize_images_to_webp(nest_dir, nest_out, recursive=True)
    assert nr2["converted"] == 0 and nr2["skipped"] == 1 and nr2["total"] == 1
    assert not (nest_out / "webp").exists()

    # Mismatched --out suffixes rejected cleanly
    single = _make_image(tmp_path / "single.png", (32, 32))
    with pytest.raises(ValueError, match="must end with .webp"):
        media_optimize.collect_optimization_jobs(single, tmp_path / "wrong.png")
    with pytest.raises(ValueError, match="must be a directory"):
        media_optimize.collect_optimization_jobs(in_dir, tmp_path / "wrong.webp")

    # Duplicate stem collision (dup.png + dup.jpg -> dup.webp) raises ValueError
    dup_dir = tmp_path / "dups"
    _make_image(dup_dir / "dup.png")
    _make_image(dup_dir / "dup.jpg", fmt="JPEG")
    with pytest.raises(ValueError, match="Duplicate WebP destination"):
        media_optimize.collect_optimization_jobs(dup_dir, tmp_path / "dup_out")


def test_in_place_single_file_guard(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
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


def test_cli_json_text_corrupt_and_decompression_bomb_isolation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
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

    rc_txt = cli_main(["optimize-media", str(in_dir), "--out", str(out_dir), "--fit", "80x80"])
    assert rc_txt == 0
    assert "0 converted, 1 skipped, 0 failed" in capsys.readouterr().out

    # Corrupt file produces failed count and exit code 1
    (in_dir / "corrupt.png").write_bytes(b"not a real image")
    rc_bad = cli_main(
        ["optimize-media", str(in_dir), "--out", str(out_dir), "--fit", "80x80", "--json"]
    )
    assert rc_bad == 1
    bad_payload = json.loads(capsys.readouterr().out)
    assert bad_payload["ok"] is False
    assert bad_payload["failed"] == 1
    assert bad_payload["skipped"] == 1

    # DecompressionBombError is isolated per file and still emits valid JSON summary
    bomb_dir = tmp_path / "bomb_in"
    bomb_out = tmp_path / "bomb_out"
    _make_image(bomb_dir / "good.png", (40, 40))
    _make_image(bomb_dir / "huge.png", (40, 40))
    real_convert = media_optimize.convert_file_to_webp

    def fake_convert(src: Path, *args: Any, **kwargs: Any) -> dict[str, Any]:
        if Path(src).name == "huge.png":
            raise Image.DecompressionBombError("image exceeds pixel limit")
        return real_convert(src, *args, **kwargs)

    monkeypatch.setattr(media_optimize, "convert_file_to_webp", fake_convert)
    rc_bomb = cli_main(["optimize-media", str(bomb_dir), "--out", str(bomb_out), "--json"])
    assert rc_bomb == 1
    bomb_payload = json.loads(capsys.readouterr().out)
    assert bomb_payload["ok"] is False
    assert bomb_payload["converted"] == 1
    assert bomb_payload["failed"] == 1
    assert bomb_payload["errors"][0]["error_type"] == "DecompressionBombError"


def test_replace_with_retry_handles_transient_lock_and_exhaustion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "src.tmp"
    dest = tmp_path / "dest.webp"
    src.write_bytes(b"ok")
    calls = {"n": 0}
    real_replace = os.replace

    def flaky_replace(a: Any, b: Any) -> None:
        calls["n"] += 1
        if calls["n"] < 3:
            raise PermissionError("locked")
        real_replace(a, b)

    monkeypatch.setattr(os, "replace", flaky_replace)
    monkeypatch.setattr(media_optimize.time, "sleep", lambda _s: None)
    media_optimize._replace_with_retry(src, dest, attempts=4)
    assert calls["n"] == 3 and dest.read_bytes() == b"ok"

    def always_locked(a: Any, b: Any) -> None:
        raise PermissionError("still locked")

    monkeypatch.setattr(os, "replace", always_locked)
    with pytest.raises(PermissionError, match="still locked"):
        media_optimize._replace_with_retry(dest, tmp_path / "other.webp", attempts=2)


def test_cli_import_does_not_load_pillow_and_missing_pillow_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Fresh interpreter check: importing CLI must NOT eagerly import PIL
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, local_artifacts.mcp_client.cli; assert 'PIL' not in sys.modules",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    real_import = builtins.__import__

    def fake_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "PIL" or name.startswith("PIL."):
            raise ImportError("No module named 'PIL'")
        return real_import(name, *args, **kwargs)

    src = _make_image(tmp_path / "no_pil.png", (20, 20))
    monkeypatch.setattr(builtins, "__import__", fake_import)
    rc = cli_main(["optimize-media", str(src), "--json"])
    assert rc == 1
    err = json.loads(capsys.readouterr().err)
    assert "local-artifacts[media]" in err["error"]["message"]
