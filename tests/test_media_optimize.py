"""Tests for generic WebP image optimization (library + CLI)."""

from __future__ import annotations

import builtins
import json
import os
import struct
import subprocess
import sys
from array import array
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


def _swap_icc_rb_profile_bytes() -> bytes:
    """Build a valid non-sRGB ICC profile by swapping rXYZ and bXYZ tags in sRGB."""
    data = bytearray(ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes())
    tag_count = struct.unpack_from(">I", data, 128)[0]
    tags: dict[bytes, tuple[int, int, int]] = {}
    for idx in range(tag_count):
        base = 132 + idx * 12
        sig = bytes(data[base : base + 4])
        offset, length = struct.unpack_from(">II", data, base + 4)
        tags[sig] = (base, offset, length)
    r_base, r_off, r_len = tags[b"rXYZ"]
    b_base, b_off, b_len = tags[b"bXYZ"]
    struct.pack_into(">II", data, r_base + 4, b_off, b_len)
    struct.pack_into(">II", data, b_base + 4, r_off, r_len)
    return bytes(data)


def _linear_gray_icc_bytes() -> bytes:
    """Build a minimal valid linear grayscale ICC v2 profile."""
    # Use Pillow's Lab -> built-in gray transform if available, else construct minimal TRC gray ICC.
    header = bytearray(128)
    struct.pack_into(">I", header, 0, 0)  # patched below
    header[8:12] = b"\x02\x10\x00\x00"
    header[12:16] = b"mntr"
    header[16:20] = b"GRAY"
    header[20:24] = b"XYZ "
    header[36:40] = b"acsp"
    struct.pack_into(">iii", header, 68, 63190, 65536, 54061)  # D50 illuminant

    wtpt = struct.pack(">4sIiii", b"XYZ ", 0, 63190, 65536, 54061)
    gtrc = struct.pack(">4sIIH", b"curv", 0, 1, 256) + b"\x00\x00"  # gamma 1.0 (256/256)
    # Minimal desc tag
    desc_text = b"LinearGray\x00"
    desc = struct.pack(">4sII", b"desc", 0, len(desc_text)) + desc_text + b"\x00" * 16

    tags = [(b"desc", desc), (b"wtpt", wtpt), (b"kTRC", gtrc)]
    table = bytearray(struct.pack(">I", len(tags)))
    body = bytearray()
    cur_off = 128 + 4 + 12 * len(tags)
    for sig, payload in tags:
        table += struct.pack(">4sII", sig, cur_off, len(payload))
        body += payload
        pad = (-len(payload)) % 4
        body += b"\x00" * pad
        cur_off += len(payload) + pad
    full = header + table + body
    struct.pack_into(">I", full, 0, len(full))
    return bytes(full)


def test_single_png_bmp_tiff_to_webp_and_magic_bytes(tmp_path: Path) -> None:
    for ext, fmt in [(".png", "PNG"), (".bmp", "BMP"), (".tif", "TIFF")]:
        src = _make_image(tmp_path / f"photo{ext}", (160, 120), fmt=fmt)
        dest = tmp_path / "out" / f"photo_{ext[1:]}.webp"
        res = media_optimize.convert_file_to_webp(src, dest, quality=80, method=4)
        assert res["status"] == "converted"
        assert res["width"] == 160 and res["height"] == 120
        raw = dest.read_bytes()
        assert raw[:4] == b"RIFF" and raw[8:12] == b"WEBP"


def test_exif_orientation_alpha_la_palette_and_trns_preserved(tmp_path: Path) -> None:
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

    # RGBA PNG keeps alpha
    rgba_src = _make_image(tmp_path / "badge.png", (32, 32), mode="RGBA", color=(10, 20, 30, 128))
    rgba_dest = tmp_path / "badge.webp"
    media_optimize.convert_file_to_webp(rgba_src, rgba_dest)
    with Image.open(rgba_dest) as alpha_im:
        assert alpha_im.mode == "RGBA" and 120 <= alpha_im.getpixel((16, 16))[3] <= 136

    # Premultiplied La mode converts cleanly without crashing
    la_premul = Image.new("La", (16, 16), (64, 128))
    la_out = tmp_path / "la_premul.webp"
    media_optimize.save_pil_webp(la_premul, la_out)
    with Image.open(la_out) as out_la:
        assert out_la.mode == "RGBA" and 120 <= out_la.getpixel((8, 8))[3] <= 136

    # RGBA palette without info["transparency"] preserves palette alpha
    pal_im = Image.new("P", (16, 16), 0)
    pal_rgba = [10, 120, 200, 64] + [0, 0, 0, 255] * 255
    pal_im.putpalette(pal_rgba, rawmode="RGBA")
    pal_out = tmp_path / "pal_rgba.webp"
    media_optimize.save_pil_webp(pal_im, pal_out)
    with Image.open(pal_out) as out_pal:
        assert out_pal.mode == "RGBA" and 55 <= out_pal.getpixel((8, 8))[3] <= 75

    # RGB & L PNG with tRNS color-key transparency preserve alpha
    trns_rgb = _make_image(
        tmp_path / "trns_rgb.png", (16, 16), mode="RGB", color=(10, 20, 30), transparency=(10, 20, 30)
    )
    media_optimize.convert_file_to_webp(trns_rgb, tmp_path / "trns_rgb.webp")
    with Image.open(tmp_path / "trns_rgb.webp") as out_tr:
        assert out_tr.mode == "RGBA" and out_tr.getpixel((8, 8))[3] == 0

    trns_l = _make_image(tmp_path / "trns_l.png", (16, 16), mode="L", color=42, transparency=42)
    media_optimize.convert_file_to_webp(trns_l, tmp_path / "trns_l.webp")
    with Image.open(tmp_path / "trns_l.webp") as out_tl:
        assert out_tl.mode == "RGBA" and out_tl.getpixel((8, 8))[3] == 0


@pytest.mark.parametrize("mode", ["I;16", "I;16L", "I;16B", "I;16N"])
def test_u16_variants_scale_and_preserve_trns(tmp_path: Path, mode: str) -> None:
    samples = [0, 30000, 40000, 65535]
    raw_u16 = Image.new("I;16", (4, 1))
    raw_u16.putdata(samples)
    if mode == "I;16":
        im = raw_u16
    elif mode == "I;16B":
        arr = array("H", samples)
        arr.byteswap()
        im = Image.frombytes("I;16B", (4, 1), arr.tobytes())
    else:
        im = Image.frombytes(mode, (4, 1), raw_u16.tobytes())
    im.info["transparency"] = 40000
    out_p = tmp_path / f"u16_{mode.replace(';', '_')}.webp"
    media_optimize.save_pil_webp(im, out_p, quality=100)
    with Image.open(out_p) as out_im:
        assert out_im.mode == "RGBA"
        assert out_im.getpixel((0, 0))[0] <= 10
        assert 105 <= out_im.getpixel((1, 0))[0] <= 130  # opaque 30000 // 257 == 116
        assert out_im.getpixel((1, 0))[3] == 255
        assert out_im.getpixel((2, 0))[3] == 0  # tRNS 40000 transparent
        assert out_im.getpixel((3, 0))[0] >= 245
        assert out_im.getpixel((3, 0))[3] == 255


def test_mode_i_16bit_normalized_and_hdr_rejected(tmp_path: Path) -> None:
    i_ok = Image.new("I", (4, 1))
    i_ok.putdata([0, 128, 30000, 65535])
    i_ok_out = tmp_path / "mode_i_ok.webp"
    media_optimize.save_pil_webp(i_ok, i_ok_out, quality=100)
    with Image.open(i_ok_out) as out_ok:
        assert 105 <= out_ok.convert("L").getpixel((2, 0)) <= 130
        assert out_ok.convert("L").getpixel((3, 0)) >= 245

    i_bad = Image.new("I", (4, 1))
    i_bad.putdata([0, 100000, 0, 0])
    with pytest.raises(ValueError, match="range"):
        media_optimize.save_pil_webp(i_bad, tmp_path / "mode_i_bad.webp")

    f_im = Image.new("F", (4, 4), 0.5)
    with pytest.raises(ValueError, match="high-dynamic-range"):
        media_optimize.save_pil_webp(f_im, tmp_path / "hdr.webp")


def test_non_srgb_icc_gray_icc_cmyk_corrupt_icc_and_mpo(tmp_path: Path) -> None:
    swapped_icc = _swap_icc_rb_profile_bytes()
    red_src = _make_image(tmp_path / "red_swapped.png", (16, 16), mode="RGB", color=(255, 0, 0), icc_profile=swapped_icc)
    red_out = tmp_path / "red_swapped.webp"
    media_optimize.convert_file_to_webp(red_src, red_out, quality=100)
    with Image.open(red_out) as out_rb:
        assert "icc_profile" not in out_rb.info
        r, _g, b = out_rb.getpixel((8, 8))
        assert b > 200 and r < 50  # proves non-sRGB ICC transform actually ran

    # Gray linear ICC with LA and L+tRNS transforms luminance from 128 -> ~188 while keeping alpha
    gray_icc = _linear_gray_icc_bytes()
    la_gray = Image.new("LA", (16, 16), (128, 77))
    la_gray_path = tmp_path / "la_gray_icc.png"
    la_gray.save(la_gray_path, icc_profile=gray_icc)
    media_optimize.convert_file_to_webp(la_gray_path, tmp_path / "la_gray_icc.webp", quality=100)
    with Image.open(tmp_path / "la_gray_icc.webp") as out_lg:
        assert out_lg.mode == "RGBA"
        assert 170 <= out_lg.getpixel((8, 8))[0] <= 205
        assert 70 <= out_lg.getpixel((8, 8))[3] <= 85

    l_trns = Image.new("L", (16, 16), 128)
    l_trns_path = tmp_path / "l_trns_icc.png"
    l_trns.save(l_trns_path, transparency=128, icc_profile=gray_icc)
    media_optimize.convert_file_to_webp(l_trns_path, tmp_path / "l_trns_icc.webp", quality=100)
    with Image.open(tmp_path / "l_trns_icc.webp") as out_lt:
        assert out_lt.mode == "RGBA"
        assert 170 <= out_lt.getpixel((8, 8))[0] <= 205
        assert out_lt.getpixel((8, 8))[3] == 0

    # Corrupt ICC profile falls back cleanly instead of failing
    bad_icc_src = _make_image(tmp_path / "bad_icc.png", (16, 16), mode="RGB", color=(50, 100, 150))
    with Image.open(bad_icc_src) as raw_b:
        raw_b.save(bad_icc_src, icc_profile=b"not-a-valid-icc-profile")
    media_optimize.convert_file_to_webp(bad_icc_src, tmp_path / "bad_icc.webp")

    # CMYK JPEG converts cleanly to RGB WebP
    cmyk_src = _make_image(tmp_path / "print.jpg", (32, 32), mode="CMYK", color=(0, 255, 255, 0), fmt="JPEG")
    media_optimize.convert_file_to_webp(cmyk_src, tmp_path / "print.webp")
    with Image.open(tmp_path / "print.webp") as out_cmyk:
        assert out_cmyk.mode == "RGB" and out_cmyk.getpixel((16, 16))[0] > 180

    # MPO phone JPEG encodes primary frame instead of failing as animated
    mpo_src = tmp_path / "phone.jpg"
    Image.new("RGB", (32, 32), (220, 40, 40)).save(
        mpo_src, format="MPO", save_all=True, append_images=[Image.new("RGB", (16, 16), (0, 200, 0))]
    )
    media_optimize.convert_file_to_webp(mpo_src, tmp_path / "phone.webp")
    with Image.open(tmp_path / "phone.webp") as out_mpo:
        assert out_mpo.size == (32, 32) and out_mpo.getpixel((16, 16))[0] > 180

    # Animated multi-frame WebP and multi-page TIFF are rejected cleanly
    anim_path = tmp_path / "anim.webp"
    Image.new("RGB", (16, 16), (255, 0, 0)).save(
        anim_path, format="WEBP", save_all=True, append_images=[Image.new("RGB", (16, 16), (0, 255, 0))], duration=100, loop=0
    )
    with pytest.raises(ValueError, match="Animated or multi-page"):
        media_optimize.convert_file_to_webp(anim_path, tmp_path / "anim_out.webp")

    mp_tif = tmp_path / "pages.tif"
    Image.new("RGB", (16, 16), (1, 2, 3)).save(
        mp_tif, format="TIFF", save_all=True, append_images=[Image.new("RGB", (16, 16), (4, 5, 6))]
    )
    with pytest.raises(ValueError, match="Animated or multi-page"):
        media_optimize.convert_file_to_webp(mp_tif, tmp_path / "pages_out.webp")


def test_fit_extreme_aspect_ratio_and_max_side_and_limits(tmp_path: Path) -> None:
    # Extreme 10000x10 aspect ratio fits cleanly via source-box crop without allocating a 1B-pixel buffer
    extreme = _make_image(tmp_path / "banner.png", (10000, 10))
    fit_dest = tmp_path / "banner_fit.webp"
    res_fit = media_optimize.convert_file_to_webp(extreme, fit_dest, fit_size=(120, 120))
    assert res_fit["width"] == 120 and res_fit["height"] == 120

    big = _make_image(tmp_path / "wide.png", (400, 200))
    res_big = media_optimize.convert_file_to_webp(big, tmp_path / "wide_max.webp", max_side=200)
    assert res_big["width"] == 200 and res_big["height"] == 100

    small = _make_image(tmp_path / "tiny.png", (60, 40))
    res_small = media_optimize.convert_file_to_webp(small, tmp_path / "tiny_max.webp", max_side=500)
    assert res_small["width"] == 60 and res_small["height"] == 40

    with pytest.raises(ValueError, match="16383"):
        media_optimize.parse_fit_size("16384x100")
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
        media_optimize.optimize_images_to_webp(small, workers=0)


def test_cache_dest_integrity_sidecar_ownership_and_invalidation_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src_a = _make_image(tmp_path / "a.png", (100, 80), color=(255, 0, 0))
    src_b = _make_image(tmp_path / "b.png", (100, 80), color=(0, 0, 255))
    dest = tmp_path / "shared.webp"

    assert media_optimize.convert_file_to_webp(src_a, dest, quality=82)["status"] == "converted"
    sc = media_optimize._read_sidecar(dest)
    assert sc is not None and "source_path" not in sc
    assert sc["owner"] == "local-artifacts-optimize-media"
    assert len(sc["source_path_sha256"]) == 64 and len(sc["dest_sha256"]) == 64
    assert media_optimize.convert_file_to_webp(src_a, dest, quality=82)["status"] == "skipped"

    # Externally modified/truncated destination invalidates cache immediately
    dest.write_bytes(b"x")
    assert media_optimize.convert_file_to_webp(src_a, dest, quality=82)["status"] == "converted"

    # Different source with older mtime targeting the same output MUST re-encode
    old_t = dest.stat().st_mtime - 100
    os.utime(src_b, (old_t, old_t))
    assert media_optimize.convert_file_to_webp(src_b, dest, quality=82)["status"] == "converted"
    with Image.open(dest) as out_b:
        assert out_b.getpixel((50, 40))[2] > 200

    # Sidecar invalidation failure propagates and leaves existing destination untouched
    before_bytes = dest.read_bytes()

    def fail_invalid(_dest: Path) -> None:
        raise PermissionError("sidecar locked")

    monkeypatch.setattr(media_optimize, "_mark_sidecar_invalid", fail_invalid)
    with pytest.raises(PermissionError, match="sidecar locked"):
        media_optimize.convert_file_to_webp(src_a, dest, quality=60, force=True)
    assert dest.read_bytes() == before_bytes


def test_default_dir_rerun_overlap_ownership_and_existing_dir_suffix(tmp_path: Path) -> None:
    in_dir = tmp_path / "in_place_dir"
    _make_image(in_dir / "a.png", (64, 64))
    r1 = media_optimize.optimize_images_to_webp(in_dir)
    assert r1["ok"] is True and r1["converted"] == 1 and r1["skipped"] == 0
    r2 = media_optimize.optimize_images_to_webp(in_dir)
    assert r2["ok"] is True and r2["converted"] == 0 and r2["skipped"] == 1

    # Arbitrary {} sidecar is NOT accepted as optimizer ownership (both dir & direct Python API)
    owned_dir = tmp_path / "owned"
    _make_image(owned_dir / "hero.png", (64, 64))
    _make_image(owned_dir / "hero.webp", (64, 64), fmt="WEBP")
    media_optimize._params_sidecar_path(owned_dir / "hero.webp").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="no optimizer sidecar"):
        media_optimize.collect_optimization_jobs(owned_dir, None)
    with pytest.raises(ValueError, match="no optimizer sidecar"):
        media_optimize.convert_file_to_webp(owned_dir / "hero.png")
    assert len(media_optimize.collect_optimization_jobs(owned_dir, None, force=True)) == 1

    # Recursive ancestor output aliasing another job's source is rejected before any writes
    demo = tmp_path / "demo"
    _make_image(demo / "in" / "a.webp", (32, 32), fmt="WEBP")
    _make_image(demo / "in" / "in" / "a.png", (32, 32))
    with pytest.raises(ValueError, match="Overlapping input/output"):
        media_optimize.collect_optimization_jobs(demo / "in", demo, recursive=True)

    # Nested --out inside input with -r excludes output subtree cleanly
    nest_dir = tmp_path / "nested_root"
    _make_image(nest_dir / "photo.png", (64, 64))
    nest_out = nest_dir / "webp"
    nr1 = media_optimize.optimize_images_to_webp(nest_dir, nest_out, recursive=True)
    assert nr1["converted"] == 1 and nr1["total"] == 1
    nr2 = media_optimize.optimize_images_to_webp(nest_dir, nest_out, recursive=True)
    assert nr2["converted"] == 0 and nr2["skipped"] == 1 and nr2["total"] == 1
    assert not (nest_out / "webp").exists()

    # Existing directories with image-like suffixes are treated as directories for single-file input
    single = _make_image(tmp_path / "single.png", (32, 32))
    weird_dir = tmp_path / "archive.png"
    weird_dir.mkdir()
    jobs_wd = media_optimize.collect_optimization_jobs(single, weird_dir)
    assert jobs_wd == [(single, weird_dir / "single.webp")]

    # Non-existent wrong suffixes rejected
    with pytest.raises(ValueError, match="must end with .webp"):
        media_optimize.collect_optimization_jobs(single, tmp_path / "wrong.png")
    with pytest.raises(ValueError, match="must be a directory"):
        media_optimize.collect_optimization_jobs(in_dir, tmp_path / "wrong.webp")

    # Duplicate stem collision rejected
    dup_dir = tmp_path / "dups"
    _make_image(dup_dir / "dup.png")
    _make_image(dup_dir / "dup.jpg", fmt="JPEG")
    with pytest.raises(ValueError, match="Duplicate WebP destination"):
        media_optimize.collect_optimization_jobs(dup_dir, tmp_path / "dup_out")


def test_parallel_workers_and_posix_umask_permissions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    batch_in = tmp_path / "batch_in"
    batch_out = tmp_path / "batch_out"
    for idx in range(6):
        _make_image(batch_in / f"img_{idx:02d}.png", (80, 60), color=(idx * 30, 100, 150))
    summary = media_optimize.optimize_images_to_webp(batch_in, batch_out, workers=4)
    assert summary["ok"] is True and summary["converted"] == 6 and summary["failed"] == 0
    assert [Path(r["src"]).name for r in summary["results"]] == [f"img_{i:02d}.png" for i in range(6)]

    # Verify POSIX creation passes 0o666 so OS applies umask (no forced 0o644) and preserves mode on overwrite
    opened_modes: list[int] = []
    chmod_modes: list[int] = []
    real_open = os.open

    def fake_open(path: str, flags: int, mode: int = 0o777) -> int:
        opened_modes.append(mode)
        return real_open(path, flags)

    monkeypatch.setattr(media_optimize.os, "name", "posix")
    monkeypatch.setattr(media_optimize.os, "open", fake_open)
    monkeypatch.setattr(media_optimize.os, "chmod", lambda _p, m: chmod_modes.append(m))

    new_dest = tmp_path / "perm_new.webp"
    media_optimize._atomic_write(new_dest, ".perm.", ".tmp", lambda p: p.write_bytes(b"v1"))
    assert opened_modes[-1] == 0o666 and chmod_modes == []

    # Overwriting existing dest restores its existing st_mode
    media_optimize._atomic_write(new_dest, ".perm.", ".tmp", lambda p: p.write_bytes(b"v2"))
    assert len(chmod_modes) == 1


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
    assert payload["ok"] is True and payload["converted"] == 1 and payload["fit_size"] == [80, 80]

    rc_txt = cli_main(["optimize-media", str(in_dir), "--out", str(out_dir), "--fit", "80x80"])
    assert rc_txt == 0
    assert "0 converted, 1 skipped, 0 failed" in capsys.readouterr().out

    (in_dir / "corrupt.png").write_bytes(b"not a real image")
    rc_bad = cli_main(
        ["optimize-media", str(in_dir), "--out", str(out_dir), "--fit", "80x80", "--json"]
    )
    assert rc_bad == 1
    bad_payload = json.loads(capsys.readouterr().out)
    assert bad_payload["ok"] is False and bad_payload["failed"] == 1 and bad_payload["skipped"] == 1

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
    assert bomb_payload["ok"] is False and bomb_payload["converted"] == 1 and bomb_payload["failed"] == 1
    assert bomb_payload["errors"][0]["error_type"] == "DecompressionBombError"


def test_replace_with_retry_and_lazy_pillow_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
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

    # Non-retryable error fails on first try
    non_retry = {"n": 0}

    def fail_immediate(_a: Any, _b: Any) -> None:
        non_retry["n"] += 1
        raise FileNotFoundError("gone")

    monkeypatch.setattr(os, "replace", fail_immediate)
    with pytest.raises(FileNotFoundError):
        media_optimize._replace_with_retry(dest, tmp_path / "other.webp", attempts=4)
    assert non_retry["n"] == 1

    # Fresh interpreter check: importing CLI must NOT eagerly import PIL
    proc = subprocess.run(
        [sys.executable, "-c", "import sys, local_artifacts.mcp_client.cli; assert 'PIL' not in sys.modules"],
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

    img = _make_image(tmp_path / "no_pil.png", (20, 20))
    monkeypatch.setattr(builtins, "__import__", fake_import)
    rc = cli_main(["optimize-media", str(img), "--json"])
    assert rc == 1
    assert "local-artifacts[media]" in json.loads(capsys.readouterr().err)["error"]["message"]
