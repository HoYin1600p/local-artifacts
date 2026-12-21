"""Pure stdlib media extension/MIME normalization, magic-byte sniffing, and dimension parsing."""

from __future__ import annotations

import struct
from urllib.parse import unquote

from local_artifacts.core.constants import (
    EXT_TO_MEDIA_MIME,
    MEDIA_MIME_TO_EXT,
    ErrorCode,
)
from local_artifacts.core.errors import LocalArtifactsError

# Common MIME aliases normalized before cross-checking against the strict 10-format allowlist.
_MIME_ALIASES: dict[str, str] = {
    "image/jpg": "image/jpeg",
    "audio/mp3": "audio/mpeg",
    "audio/x-mp3": "audio/mpeg",
    "audio/x-mpeg": "audio/mpeg",
    "audio/x-wav": "audio/wav",
    "audio/wave": "audio/wav",
    "audio/vnd.wave": "audio/wav",
    "video/x-quicktime": "video/quicktime",
}

_MP4_BRANDS: frozenset[bytes] = frozenset(
    {
        b"isom",
        b"iso2",
        b"iso3",
        b"iso4",
        b"iso5",
        b"iso6",
        b"iso7",
        b"iso8",
        b"iso9",
        b"mp41",
        b"mp42",
        b"avc1",
        b"M4V ",
        b"M4A ",
        b"M4B ",
        b"M4P ",
        b"f4v ",
        b"f4p ",
        b"f4a ",
        b"f4b ",
        b"dash",
        b"av01",
        b"hev1",
        b"hvc1",
        b"mp71",
        b"MSNV",
    }
)

_JPEG_SOF_MARKERS: frozenset[int] = frozenset(
    {
        0xC0,
        0xC1,
        0xC2,
        0xC3,
        0xC5,
        0xC6,
        0xC7,
        0xC9,
        0xCA,
        0xCB,
        0xCD,
        0xCE,
        0xCF,
    }
)


def _normalize_declared_ext(declared_ext: str) -> str:
    return (declared_ext or "").strip().lstrip(".").lower()


def _normalize_declared_mime(declared_mime: str) -> str:
    base = (declared_mime or "").split(";", 1)[0].strip().lower()
    return _MIME_ALIASES.get(base, base)


def _extract_ext_from_filename(filename: str) -> str:
    decoded = unquote(filename or "")
    basename = decoded.replace("\\", "/").rsplit("/", 1)[-1].strip()
    if "." not in basename:
        return ""
    return basename.rsplit(".", 1)[1].strip().lower()


def validate_ext_and_mime(declared_ext: str, content_type: str = "") -> tuple[str, str]:
    """Validate a declared file extension (NOT a filename) and optional Content-Type.

    Returns ``(expected_mime, canonical_ext)`` or raises
    ``LocalArtifactsError(ErrorCode.UNSUPPORTED_MEDIA_TYPE, ...)``.
    """
    ext = _normalize_declared_ext(declared_ext)
    if ext not in EXT_TO_MEDIA_MIME:
        raise LocalArtifactsError(
            ErrorCode.UNSUPPORTED_MEDIA_TYPE,
            f"Unsupported media file extension: {declared_ext!r}.",
        )
    expected_mime = EXT_TO_MEDIA_MIME[ext]
    canonical_ext = MEDIA_MIME_TO_EXT[expected_mime]

    norm_mime = _normalize_declared_mime(content_type)
    if norm_mime and norm_mime != "application/octet-stream":
        if norm_mime not in MEDIA_MIME_TO_EXT:
            raise LocalArtifactsError(
                ErrorCode.UNSUPPORTED_MEDIA_TYPE,
                f"Unsupported media Content-Type: {content_type!r}.",
            )
        if norm_mime != expected_mime:
            raise LocalArtifactsError(
                ErrorCode.UNSUPPORTED_MEDIA_TYPE,
                f"Content-Type {norm_mime!r} does not match file extension '.{canonical_ext}'.",
            )
    return expected_mime, canonical_ext


def _parse_png_dimensions(prefix: bytes) -> tuple[int | None, int | None]:
    if len(prefix) >= 24 and prefix[12:16] == b"IHDR":
        width, height = struct.unpack(">II", prefix[16:24])
        if width > 0 and height > 0:
            return int(width), int(height)
    return None, None


def _parse_gif_dimensions(prefix: bytes) -> tuple[int | None, int | None]:
    if len(prefix) >= 10:
        width, height = struct.unpack("<HH", prefix[6:10])
        if width > 0 and height > 0:
            return int(width), int(height)
    return None, None


def _parse_webp_dimensions(prefix: bytes) -> tuple[int | None, int | None]:
    if len(prefix) < 20:
        return None, None
    chunk_type = prefix[12:16]
    if chunk_type == b"VP8X" and len(prefix) >= 30:
        width = int.from_bytes(prefix[24:27], "little") + 1
        height = int.from_bytes(prefix[27:30], "little") + 1
        if width > 0 and height > 0:
            return width, height
    elif chunk_type == b"VP8L" and len(prefix) >= 25 and prefix[20] == 0x2F:
        bits = struct.unpack("<I", prefix[21:25])[0]
        width = (bits & 0x3FFF) + 1
        height = ((bits >> 14) & 0x3FFF) + 1
        if width > 0 and height > 0:
            return width, height
    elif chunk_type == b"VP8 " and len(prefix) >= 30 and prefix[23:26] == b"\x9d\x01\x2a":
        width = struct.unpack("<H", prefix[26:28])[0] & 0x3FFF
        height = struct.unpack("<H", prefix[28:30])[0] & 0x3FFF
        if width > 0 and height > 0:
            return width, height
    return None, None


def _parse_jpeg_dimensions(prefix: bytes) -> tuple[int | None, int | None]:
    length = len(prefix)
    idx = 2
    while idx < length:
        if prefix[idx] != 0xFF:
            idx += 1
            continue
        while idx < length and prefix[idx] == 0xFF:
            idx += 1
        if idx >= length:
            break
        marker = prefix[idx]
        idx += 1
        # Standalone markers without length payload
        if marker in {0x00, 0x01} or 0xD0 <= marker <= 0xD8:
            continue
        if marker in {0xD9, 0xDA}:
            break
        if idx + 2 > length:
            break
        seg_len = struct.unpack(">H", prefix[idx : idx + 2])[0]
        if seg_len < 2 or idx + seg_len > length:
            break
        if marker in _JPEG_SOF_MARKERS and seg_len >= 7:
            height, width = struct.unpack(">HH", prefix[idx + 3 : idx + 7])
            if width > 0 and height > 0:
                return int(width), int(height)
            return None, None
        idx += seg_len
    return None, None


def _read_ebml_vint(data: bytes, offset: int) -> tuple[int, int] | None:
    """Decode an EBML variable-size integer, returning ``(value, next_offset)`` or ``None``."""
    if offset >= len(data):
        return None
    first = data[offset]
    if first == 0:
        return None
    length = 1
    mask = 0x80
    while length <= 8 and not (first & mask):
        length += 1
        mask >>= 1
    if length > 8 or offset + length > len(data):
        return None
    value = first & (mask - 1)
    for i in range(1, length):
        value = (value << 8) | data[offset + i]
    return value, offset + length


def _ebml_id_len(first_byte: int) -> int:
    """Return the EBML element ID byte length (1..4) or 5 if invalid."""
    id_len = 1
    id_mask = 0x80
    while id_len <= 4 and not (first_byte & id_mask):
        id_len += 1
        id_mask >>= 1
    return id_len


def _sniff_webm(prefix: bytes) -> bool:
    """Check EBML header signature and verify DocType is ``webm`` within the bounded prefix."""
    if len(prefix) < 4 or prefix[0:4] != b"\x1a\x45\xdf\xa3":
        return False
    size_res = _read_ebml_vint(prefix, 4)
    if size_res is None:
        return False
    ebml_size, header_start = size_res
    header_end = min(len(prefix), header_start + ebml_size)
    pos = header_start
    while pos + 2 <= header_end:
        id_start = pos
        if prefix[pos : pos + 2] == b"\x42\x82":
            len_res = _read_ebml_vint(prefix, pos + 2)
            if len_res is None:
                return False
            str_len, str_start = len_res
            str_end = str_start + str_len
            if str_end > len(prefix):
                return False
            doc_type = prefix[str_start:str_end].rstrip(b"\x00").lower()
            return doc_type == b"webm"
        # Advance across sibling EBML header elements if possible
        id_len = _ebml_id_len(prefix[pos])
        if id_len > 4 or pos + id_len > header_end:
            break
        elem_len_res = _read_ebml_vint(prefix, pos + id_len)
        if elem_len_res is None:
            break
        elem_size, elem_data_start = elem_len_res
        next_pos = elem_data_start + elem_size
        if next_pos <= id_start or next_pos > header_end:
            break
        pos = next_pos
    return False


def _sniff_ftyp(prefix: bytes) -> str | None:
    """Distinguish ISO BMFF MP4 from Apple QuickTime MOV using ``ftyp`` major/compatible brands."""
    if len(prefix) < 12 or prefix[4:8] != b"ftyp":
        return None
    box_size = struct.unpack(">I", prefix[0:4])[0]
    major = prefix[8:12]
    compat_start = 16
    if box_size == 1:
        if len(prefix) < 20:
            return None
        ext_size = struct.unpack(">Q", prefix[8:16])[0]
        major = prefix[16:20]
        compat_start = 24
        box_end = min(len(prefix), ext_size) if ext_size >= 24 else len(prefix)
    elif box_size == 0:
        box_end = len(prefix)
    elif box_size >= 12:
        box_end = min(len(prefix), box_size)
    else:
        return None

    compat_brands = [
        prefix[pos : pos + 4] for pos in range(compat_start, box_end - 3, 4)
    ]

    if major == b"qt  ":
        return "video/quicktime"
    if major in _MP4_BRANDS or any(b in _MP4_BRANDS for b in compat_brands):
        return "video/mp4"
    if b"qt  " in compat_brands:
        return "video/quicktime"
    return None


def _sniff_mp3(prefix: bytes) -> bool:
    """Match ID3v2 header or valid MPEG audio frame sync header."""
    if prefix.startswith(b"ID3"):
        if len(prefix) < 10:
            return False
        ver_major, ver_minor, flags = prefix[3], prefix[4], prefix[5]
        size_bytes = prefix[6:10]
        return (
            ver_major in {2, 3, 4}
            and ver_minor < 0xFF
            and (flags & 0x0F) == 0
            and all(b < 0x80 for b in size_bytes)
        )
    if len(prefix) >= 3 and prefix[0] == 0xFF and (prefix[1] & 0xE0) == 0xE0:
        mpeg_ver = (prefix[1] >> 3) & 0x03
        layer = (prefix[1] >> 1) & 0x03
        bitrate_idx = (prefix[2] >> 4) & 0x0F
        sample_rate_idx = (prefix[2] >> 2) & 0x03
        return mpeg_ver != 0x01 and layer != 0x00 and bitrate_idx != 0x0F and sample_rate_idx != 0x03
    return False


def _sniff_magic_and_dimensions(prefix: bytes) -> tuple[str | None, int | None, int | None]:
    """Detect canonical MIME type and optional pixel dimensions from magic bytes."""
    if prefix.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", *_parse_png_dimensions(prefix)
    if prefix.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif", *_parse_gif_dimensions(prefix)
    if len(prefix) >= 12 and prefix[0:4] == b"RIFF" and prefix[8:12] == b"WEBP":
        return "image/webp", *_parse_webp_dimensions(prefix)
    if prefix.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", *_parse_jpeg_dimensions(prefix)
    if len(prefix) >= 12 and prefix[4:8] == b"ftyp":
        return _sniff_ftyp(prefix), None, None
    if prefix.startswith(b"\x1a\x45\xdf\xa3"):
        return ("video/webm" if _sniff_webm(prefix) else None), None, None
    if len(prefix) >= 12 and prefix[0:4] == b"RIFF" and prefix[8:12] == b"WAVE":
        return "audio/wav", None, None
    if len(prefix) >= 4 and prefix[0:4] == b"OggS":
        return "audio/ogg", None, None
    if _sniff_mp3(prefix):
        return "audio/mpeg", None, None
    return None, None, None


def sniff_media_header(
    prefix: bytes,
    declared_ext: str,
    declared_mime: str = "",
) -> tuple[str, str, int | None, int | None]:
    """Validate declared ext/MIME against magic bytes using pure stdlib parsing.

    Returns ``(canonical_mime, canonical_ext, width, height)``. Raises
    ``LocalArtifactsError(ErrorCode.UNSUPPORTED_MEDIA_TYPE, ...)`` on any
    unsupported format, empty input, or extension/MIME/magic-byte mismatch.

    Note: Container header validation cannot guarantee that a browser supports
    every internal audio/video codec inside an MP4, MOV, WebM, or OGG stream.
    """
    if not prefix:
        raise LocalArtifactsError(ErrorCode.UNSUPPORTED_MEDIA_TYPE, "Empty media upload is not allowed.")

    expected_mime, canonical_ext = validate_ext_and_mime(declared_ext, declared_mime)
    sniffed_mime, width, height = _sniff_magic_and_dimensions(prefix)

    if sniffed_mime is None:
        raise LocalArtifactsError(
            ErrorCode.UNSUPPORTED_MEDIA_TYPE,
            f"Unrecognized or unsupported media content for extension '.{canonical_ext}'.",
        )
    if sniffed_mime != expected_mime:
        raise LocalArtifactsError(
            ErrorCode.UNSUPPORTED_MEDIA_TYPE,
            f"Media content ({sniffed_mime}) does not match declared extension '.{canonical_ext}'.",
        )
    return sniffed_mime, canonical_ext, width, height
