"""Images, audio/video, markup and archive cleaners.

Everything here is lossless: image/media payloads are never re-encoded.
Each ``clean_*`` handler has signature ``(path, options) -> list[str]`` and
returns the human readable list of removed items (empty list == already clean).
Pure ``bytes -> (bytes, removed)`` helpers are exposed for reuse (e.g. images
embedded inside Office documents).
"""

from __future__ import annotations

import io
import os
import re
import shutil
import struct
import xml.etree.ElementTree as ET
import zipfile
from typing import Callable

from .base import (
    CleanOptions,
    SkipFile,
    ValidationError,
    atomic_replace_with,
    atomic_write_bytes,
    read_bytes,
)

try:  # optional, used for validation only
    from PIL import Image  # type: ignore

    Image.MAX_IMAGE_PIXELS = None
except Exception:  # pragma: no cover
    Image = None  # type: ignore

try:
    import mutagen  # type: ignore
except Exception:  # pragma: no cover
    mutagen = None  # type: ignore


# ==========================================================================
# PNG
# ==========================================================================

PNG_SIG = b"\x89PNG\r\n\x1a\n"
# Ancillary chunks that affect rendering (or animation) and carry no identity.
_PNG_KEEP_ANCILLARY = {
    b"tRNS", b"gAMA", b"cHRM", b"sRGB", b"iCCP", b"sBIT", b"bKGD", b"pHYs",
    b"hIST", b"sPLT", b"acTL", b"fcTL", b"fdAT", b"cICP", b"mDCV", b"cLLI",
}
_PNG_NAMES = {
    b"tEXt": "PNG text (tEXt)", b"zTXt": "PNG compressed text (zTXt)",
    b"iTXt": "PNG international text (iTXt)", b"eXIf": "EXIF (eXIf)",
    b"tIME": "Last-modified time (tIME)", b"caBX": "C2PA content credentials (caBX)",
    b"c2pa": "C2PA content credentials (c2pa)", b"dSIG": "Digital signature (dSIG)",
    b"vpAg": "Virtual page info (vpAg)", b"oFFs": "Image offset (oFFs)",
    b"pCAL": "Pixel calibration (pCAL)", b"sCAL": "Physical scale (sCAL)",
}


def _png_text_hint(ctype: bytes, data: bytes) -> str:
    try:
        if ctype in (b"tEXt", b"zTXt", b"iTXt"):
            key = data.split(b"\0", 1)[0].decode("latin-1")[:40]
            return f" '{key}'"
    except Exception:
        pass
    return ""


def strip_png_bytes(data: bytes) -> tuple[bytes, list[str]]:
    if not data.startswith(PNG_SIG):
        raise SkipFile("not a valid PNG file")
    out = [PNG_SIG]
    removed: list[str] = []
    pos, n = 8, len(data)
    seen_iend = False
    while pos + 8 <= n:
        length = struct.unpack(">I", data[pos:pos + 4])[0]
        ctype = data[pos + 4:pos + 8]
        end = pos + 12 + length
        if end > n:
            raise SkipFile("truncated PNG chunk")
        critical = 65 <= ctype[0] <= 90
        if critical or ctype in _PNG_KEEP_ANCILLARY:
            out.append(data[pos:end])
        else:
            removed.append(_PNG_NAMES.get(ctype, f"PNG chunk {ctype.decode('latin-1')}")
                           + _png_text_hint(ctype, data[pos + 8:pos + 8 + length]))
        pos = end
        if ctype == b"IEND":
            seen_iend = True
            break
    if not seen_iend:
        raise SkipFile("PNG has no IEND chunk (truncated?)")
    if pos < n and data[pos:].strip(b"\0"):
        removed.append(f"{n - pos} bytes of trailing data after IEND")
    return b"".join(out), removed


# ==========================================================================
# JPEG
# ==========================================================================

def _exif_orientation(app1_payload: bytes) -> int | None:
    """Read Orientation (0x0112) from an APP1 Exif payload (after length)."""
    if not app1_payload.startswith(b"Exif\0\0"):
        return None
    t = app1_payload[6:]
    if len(t) < 8:
        return None
    bo = {b"II": "<", b"MM": ">"}.get(t[:2])
    if bo is None:
        return None
    try:
        ifd = struct.unpack(bo + "I", t[4:8])[0]
        count = struct.unpack(bo + "H", t[ifd:ifd + 2])[0]
        for i in range(count):
            e = ifd + 2 + 12 * i
            tag, typ = struct.unpack(bo + "HH", t[e:e + 4])
            if tag == 0x0112 and typ == 3:
                v = struct.unpack(bo + "H", t[e + 8:e + 10])[0]
                return v if 1 <= v <= 8 else None
    except struct.error:
        return None
    return None


def _minimal_exif_app1(orientation: int) -> bytes:
    tiff = b"II*\0" + struct.pack("<I", 8) + struct.pack("<H", 1) + \
        struct.pack("<HHIHH", 0x0112, 3, 1, orientation, 0) + struct.pack("<I", 0)
    payload = b"Exif\0\0" + tiff
    return b"\xff\xe1" + struct.pack(">H", len(payload) + 2) + payload


def _jpeg_segment_name(marker: int, payload: bytes) -> str:
    if marker == 0xE1:
        if payload.startswith(b"Exif"):
            return "EXIF (APP1)"
        if b"ns.adobe.com/xap" in payload[:64] or payload.startswith(b"http://ns.adobe.com"):
            return "XMP (APP1)"
        return "APP1 metadata"
    if marker == 0xEC:
        return "Ducky/Photoshop (APP12)"
    if marker == 0xED:
        return "IPTC/Photoshop (APP13)"
    if marker == 0xEB:
        return "JUMBF/C2PA content credentials (APP11)"
    if marker == 0xFE:
        return "JPEG comment (COM)"
    if marker == 0xE0:
        return "JFIF extension/thumbnail (APP0)"
    if marker == 0xE2:
        return "APP2 " + ("MPF" if payload.startswith(b"MPF") else "metadata")
    return f"APP{marker - 0xE0} metadata"


def _jpeg_keep_segment(marker: int, payload: bytes) -> bool:
    if marker == 0xE0:
        return payload.startswith(b"JFIF\0")
    if marker == 0xE2:
        return payload.startswith(b"ICC_PROFILE\0")
    if marker == 0xEE:
        # Adobe APP14 holds the colour-transform flag needed to decode
        # CMYK/YCCK JPEGs correctly; it carries no identifying data.
        return payload.startswith(b"Adobe")
    if 0xE1 <= marker <= 0xEF or marker == 0xFE:
        return False
    return True


def strip_jpeg_bytes(data: bytes) -> tuple[bytes, list[str]]:
    if not data.startswith(b"\xff\xd8"):
        raise SkipFile("not a valid JPEG file")
    n = len(data)
    out = [b"\xff\xd8"]
    removed: list[str] = []
    orientation: int | None = None
    pos = 2
    inserted_orientation = False
    in_scan = False
    eoi_found = False
    while pos < n:
        if in_scan:
            # Entropy coded data: find next real marker
            idx = pos
            while True:
                idx = data.find(b"\xff", idx)
                if idx < 0 or idx + 1 >= n:
                    raise SkipFile("JPEG ends inside scan data (truncated)")
                nxt = data[idx + 1]
                if nxt == 0x00 or 0xD0 <= nxt <= 0xD7 or nxt == 0xFF:
                    idx += 1 if nxt == 0xFF else 2
                    continue
                break
            out.append(data[pos:idx])
            pos = idx
            in_scan = False
            continue
        if data[pos] != 0xFF:
            raise SkipFile("corrupt JPEG marker stream")
        # skip fill bytes
        while pos + 1 < n and data[pos + 1] == 0xFF:
            pos += 1
        if pos + 1 >= n:
            raise SkipFile("truncated JPEG")
        marker = data[pos + 1]
        if marker == 0xD9:  # EOI
            out.append(b"\xff\xd9")
            pos += 2
            eoi_found = True
            break
        if 0xD0 <= marker <= 0xD7 or marker == 0x01:
            out.append(data[pos:pos + 2])
            pos += 2
            continue
        if pos + 4 > n:
            raise SkipFile("truncated JPEG segment")
        seglen = struct.unpack(">H", data[pos + 2:pos + 4])[0]
        end = pos + 2 + seglen
        if seglen < 2 or end > n:
            raise SkipFile("corrupt JPEG segment length")
        payload = data[pos + 4:end]
        if _jpeg_keep_segment(marker, payload):
            if not inserted_orientation and marker not in (0xE0,) and orientation and orientation != 1:
                out.append(_minimal_exif_app1(orientation))
                inserted_orientation = True
            out.append(data[pos:end])
        else:
            if marker == 0xE1 and orientation is None:
                orientation = _exif_orientation(payload)
            removed.append(_jpeg_segment_name(marker, payload))
        pos = end
        if marker == 0xDA:
            in_scan = True
    if not eoi_found:
        raise SkipFile("JPEG has no end-of-image marker (truncated?)")
    if pos < n and data[pos:].strip(b"\0"):
        removed.append(f"{n - pos} bytes of trailing data after image (thumbnails/MPF/embedded extras)")
    if orientation and orientation != 1 and inserted_orientation:
        removed.append(f"(kept EXIF orientation={orientation} so the image displays upright)")
    return b"".join(out), removed


# ==========================================================================
# WebP
# ==========================================================================

_WEBP_KEEP = {b"VP8 ", b"VP8L", b"VP8X", b"ALPH", b"ANIM", b"ANMF", b"ICCP"}


def strip_webp_bytes(data: bytes) -> tuple[bytes, list[str]]:
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        raise SkipFile("not a valid WebP file")
    riff_end = min(len(data), 8 + struct.unpack("<I", data[4:8])[0])
    pos = 12
    chunks: list[bytes] = []
    removed: list[str] = []
    while pos + 8 <= riff_end:
        fourcc = data[pos:pos + 4]
        size = struct.unpack("<I", data[pos + 4:pos + 8])[0]
        end = pos + 8 + size + (size & 1)
        if pos + 8 + size > riff_end:
            raise SkipFile("truncated WebP chunk")
        if fourcc in _WEBP_KEEP:
            chunk = bytearray(data[pos:min(end, riff_end)])
            if len(chunk) & 1:
                chunk.append(0)
            chunks.append(chunk)
        else:
            removed.append(
                {b"EXIF": "EXIF", b"XMP ": "XMP", b"JUMB": "JUMBF/C2PA content credentials (JUMB)"}.get(
                    fourcc, f"WebP chunk {fourcc.decode('latin-1').strip()}"
                )
            )
        pos = end
    if not removed:
        return data, []
    for c in chunks:
        if c[:4] == b"VP8X" and len(c) >= 9:
            c[8] &= ~(0x08 | 0x04) & 0xFF  # clear EXIF + XMP flags
    body = b"WEBP" + b"".join(bytes(c) for c in chunks)
    return b"RIFF" + struct.pack("<I", len(body)) + body, removed


# ==========================================================================
# GIF
# ==========================================================================

_GIF_KEEP_APPS = (b"NETSCAPE2.0", b"ANIMEXTS1.0")


def _gif_skip_subblocks(data: bytes, pos: int) -> int:
    n = len(data)
    while True:
        if pos >= n:
            raise SkipFile("truncated GIF")
        size = data[pos]
        pos += 1
        if size == 0:
            return pos
        pos += size


def strip_gif_bytes(data: bytes) -> tuple[bytes, list[str]]:
    if data[:6] not in (b"GIF87a", b"GIF89a") or len(data) < 13:
        raise SkipFile("not a valid GIF file")
    flags = data[10]
    pos = 13
    if flags & 0x80:
        pos += 3 * (2 ** ((flags & 7) + 1))
    out = [data[:pos]]
    removed: list[str] = []
    n = len(data)
    while True:
        if pos >= n:
            raise SkipFile("GIF has no trailer (truncated?)")
        b = data[pos]
        if b == 0x3B:
            out.append(b"\x3b")
            pos += 1
            break
        if b == 0x2C:
            start = pos
            if pos + 10 > n:
                raise SkipFile("truncated GIF")
            lflags = data[pos + 9]
            pos += 10
            if lflags & 0x80:
                pos += 3 * (2 ** ((lflags & 7) + 1))
            pos += 1  # LZW min code size
            pos = _gif_skip_subblocks(data, pos)
            out.append(data[start:pos])
        elif b == 0x21:
            start = pos
            label = data[pos + 1] if pos + 1 < n else -1
            end = _gif_skip_subblocks(data, pos + 2)
            if label == 0xFE:
                removed.append("GIF comment")
            elif label == 0xFF:
                ident = data[pos + 3:pos + 14] if (pos + 2 < n and data[pos + 2] == 11) else b""
                if ident in _GIF_KEEP_APPS:
                    out.append(data[start:end])
                else:
                    if ident.startswith(b"XMP Data"):
                        tag_desc = "(XMP)"
                    elif b"c2pa" in ident.lower():
                        tag_desc = "(C2PA)"
                    else:
                        tag_desc = repr(ident.decode("latin-1"))
                    removed.append("GIF application data " + tag_desc)
            else:
                out.append(data[start:end])
            pos = end
        else:
            raise SkipFile("corrupt GIF block")
    if pos < n and data[pos:].strip(b"\0"):
        removed.append(f"{n - pos} bytes of trailing data after GIF trailer")
    if not removed:
        return data, []
    return b"".join(out), removed


# ==========================================================================
# TIFF (in-place IFD rewrite; pixel data untouched)
# ==========================================================================

_TIFF_TYPE_SIZES = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8, 11: 4, 12: 8, 13: 4, 16: 8, 17: 8, 18: 8}
_TIFF_STRIP_TAGS = {
    269: "DocumentName", 270: "ImageDescription", 271: "Make", 272: "Model", 285: "PageName",
    305: "Software", 306: "DateTime", 315: "Artist", 316: "HostComputer", 33432: "Copyright",
    700: "XMP", 33723: "IPTC", 34377: "Photoshop resources", 34665: "EXIF IFD",
    34853: "GPS IFD", 40965: "Interop IFD", 37724: "Photoshop layer data (ImageSourceData)",
    50708: "UniqueCameraModel", 42016: "ImageUniqueID", 42032: "CameraOwnerName",
    42033: "BodySerialNumber", 18246: "Rating", 18249: "RatingPercent", 40091: "XPTitle",
    40092: "XPComment", 40093: "XPAuthor", 40094: "XPKeywords", 40095: "XPSubject",
    36867: "DateTimeOriginal", 36868: "DateTimeDigitized", 37500: "MakerNote", 37510: "UserComment",
}
_TIFF_SUBIFD_TAGS = {34665, 34853, 40965}


def _tiff_values(buf: bytearray, bo: str, e: int) -> list[int]:
    """Read SHORT/LONG array values of an IFD entry (offsets / byte counts)."""
    typ, count = struct.unpack(bo + "HI", buf[e + 2:e + 8])
    if typ not in (3, 4) or count > 10_000_000:
        return []
    w = 2 if typ == 3 else 4
    fmt = bo + ("H" if typ == 3 else "I") * count
    if w * count <= 4:
        return list(struct.unpack(fmt, buf[e + 8:e + 8 + w * count]))
    off = struct.unpack(bo + "I", buf[e + 8:e + 12])[0]
    if off + w * count > len(buf):
        return []
    return list(struct.unpack(fmt, buf[off:off + w * count]))


def strip_tiff_bytes(data: bytes) -> tuple[bytes, list[str]]:
    if len(data) < 8 or data[:2] not in (b"II", b"MM"):
        raise SkipFile("not a valid TIFF file")
    bo = "<" if data[:2] == b"II" else ">"
    magic = struct.unpack(bo + "H", data[2:4])[0]
    if magic == 43:
        raise SkipFile("BigTIFF is not supported for lossless metadata removal")
    if magic != 42:
        raise SkipFile("not a valid TIFF file")
    buf = bytearray(data)
    n = len(buf)
    removed: list[str] = []
    zero_ranges: list[tuple[int, int]] = []

    def entry_value_range(e: int) -> tuple[int, int] | None:
        typ, count = struct.unpack(bo + "HI", buf[e + 2:e + 8])
        size = _TIFF_TYPE_SIZES.get(typ, 1) * count
        if size <= 4:
            return None
        off = struct.unpack(bo + "I", buf[e + 8:e + 12])[0]
        if off + size > n:
            return None
        return off, off + size

    def zap_ifd(off: int, depth: int = 0) -> None:
        """Zero an entire (sub)IFD including its out-of-line values."""
        if depth > 4 or off + 2 > n:
            return
        count = struct.unpack(bo + "H", buf[off:off + 2])[0]
        if off + 2 + 12 * count + 4 > n:
            return
        for i in range(count):
            e = off + 2 + 12 * i
            r = entry_value_range(e)
            if r:
                zero_ranges.append(r)
        zero_ranges.append((off, off + 2 + 12 * count + 4))

    visited: set[int] = set()
    ifd = struct.unpack(bo + "I", buf[4:8])[0]
    while ifd and ifd not in visited and ifd + 2 <= n:
        visited.add(ifd)
        count = struct.unpack(bo + "H", buf[ifd:ifd + 2])[0]
        table_end = ifd + 2 + 12 * count
        if table_end + 4 > n:
            raise SkipFile("corrupt TIFF IFD")
        next_ifd = buf[table_end:table_end + 4]
        keep: list[bytes] = []
        for i in range(count):
            e = ifd + 2 + 12 * i
            tag = struct.unpack(bo + "H", buf[e:e + 2])[0]
            if tag in _TIFF_STRIP_TAGS:
                removed.append(_TIFF_STRIP_TAGS[tag])
                if tag in _TIFF_SUBIFD_TAGS:
                    sub = struct.unpack(bo + "I", buf[e + 8:e + 12])[0]
                    zap_ifd(sub)
                else:
                    r = entry_value_range(e)
                    if r:
                        zero_ranges.append(r)
            else:
                keep.append(bytes(buf[e:e + 12]))
        if len(keep) != count:
            new = struct.pack(bo + "H", len(keep)) + b"".join(keep) + bytes(next_ifd)
            buf[ifd:ifd + len(new)] = new
            buf[ifd + len(new):table_end + 4] = b"\0" * (table_end + 4 - ifd - len(new))
        ifd = struct.unpack(bo + "I", next_ifd)[0]
    if not removed:
        return data, []
    # Never zero anything still referenced by a kept IFD entry or IFD table.
    protected: list[tuple[int, int]] = []
    for ifd in visited:
        count = struct.unpack(bo + "H", buf[ifd:ifd + 2])[0]
        protected.append((ifd, ifd + 2 + 12 * count + 4))
        for i in range(count):
            r = entry_value_range(ifd + 2 + 12 * i)
            if r:
                protected.append(r)
            e = ifd + 2 + 12 * i
            tag = struct.unpack(bo + "H", buf[e:e + 2])[0]
            if tag in (273, 324):
                # strip/tile offsets -> protect pixel data ranges
                offs = _tiff_values(buf, bo, e)
                sizes_tag = 279 if tag == 273 else 325
                sizes = []
                for j in range(count):
                    e2 = ifd + 2 + 12 * j
                    if struct.unpack(bo + "H", buf[e2:e2 + 2])[0] == sizes_tag:
                        sizes = _tiff_values(buf, bo, e2)
                for o, s in zip(offs, sizes):
                    protected.append((o, o + s))
    for a, b in zero_ranges:
        if any(a < pb and pa < b for pa, pb in protected):
            continue
        buf[a:b] = b"\0" * (b - a)
    return bytes(buf), removed


# ==========================================================================
# Image handler
# ==========================================================================

_IMAGE_STRIPPERS: dict[str, Callable[[bytes], tuple[bytes, list[str]]]] = {
    ".png": strip_png_bytes, ".apng": strip_png_bytes,
    ".jpg": strip_jpeg_bytes, ".jpeg": strip_jpeg_bytes, ".jpe": strip_jpeg_bytes, ".jfif": strip_jpeg_bytes,
    ".webp": strip_webp_bytes, ".gif": strip_gif_bytes, ".tif": strip_tiff_bytes, ".tiff": strip_tiff_bytes,
}


def strip_image_bytes(data: bytes) -> tuple[bytes, list[str]] | None:
    """Sniff format and strip; returns None for unknown formats."""
    if data.startswith(PNG_SIG):
        return strip_png_bytes(data)
    if data.startswith(b"\xff\xd8\xff"):
        return strip_jpeg_bytes(data)
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return strip_webp_bytes(data)
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return strip_gif_bytes(data)
    if data[:4] in (b"II*\0", b"MM\0*"):
        return strip_tiff_bytes(data)
    return None


def clean_image_bytes(data: bytes, ext: str = "") -> tuple[bytes, list[str]]:
    """Losslessly strip metadata from in-memory image bytes (PNG/JPEG/WebP/GIF/TIFF).

    Returns ``(cleaned_bytes, removed_items)``. Unsupported or invalid inputs are
    returned unchanged with an empty ``removed_items`` list so embedded-media
    callers (e.g. Office/ODF cleaners) never fail on EMF/WMF/etc.
    """
    if not data:
        return data, []
    try:
        res = strip_image_bytes(data)
        if res is None and ext:
            norm_ext = ext.lower() if ext.startswith(".") else "." + ext.lower()
            stripper = _IMAGE_STRIPPERS.get(norm_ext)
            if stripper is not None:
                res = stripper(data)
        if res is None:
            return data, []
        new, removed = res
        if not removed or new == data:
            return data, []
        return new, removed
    except SkipFile:
        return data, []


def _image_validator(original: bytes) -> Callable[[str], None]:
    def validate(tmp: str) -> None:
        if Image is None:
            return
        try:
            with Image.open(io.BytesIO(original)) as a:
                orig_size, orig_frames = a.size, getattr(a, "n_frames", 1)
        except Exception:
            return  # Pillow can't read the original either; structural checks already passed
        try:
            with Image.open(tmp) as b:
                if b.size != orig_size or getattr(b, "n_frames", 1) != orig_frames:
                    raise ValidationError("image dimensions/frames changed")
                b.load()
        except ValidationError:
            raise
        except Exception as exc:
            raise ValidationError(f"cleaned image failed to decode: {exc}") from exc
    return validate


def clean_image(path: str, options: CleanOptions) -> list[str]:
    ext = os.path.splitext(path)[1].lower()
    data = read_bytes(path)
    if not data:
        raise SkipFile("empty file")
    if ext == ".bmp":
        if data[:2] != b"BM":
            raise SkipFile("not a valid BMP file")
        return []  # BMP has no metadata container
    res = strip_image_bytes(data)
    if res is None:
        stripper = _IMAGE_STRIPPERS.get(ext)
        if stripper is None:
            raise SkipFile("unrecognised image format")
        res = stripper(data)
    new, removed = res
    if not removed or new == data:
        return []
    atomic_write_bytes(path, new, _image_validator(data), options)
    return removed


# ==========================================================================
# WAV (RIFF chunk filtering, streamed)
# ==========================================================================

_WAV_KEEP = {b"fmt ", b"data", b"fact", b"cue ", b"smpl", b"inst", b"plst", b"wavl", b"slnt", b"PEAK", b"ds64"}
_WAV_NAMES = {b"LIST": "RIFF LIST/INFO tags", b"id3 ": "ID3 tag", b"ID3 ": "ID3 tag",
              b"bext": "Broadcast WAV (bext) originator info", b"iXML": "iXML metadata",
              b"_PMX": "XMP", b"DISP": "Display title", b"JUNK": "JUNK padding", b"PAD ": "padding",
              b"axml": "aXML metadata", b"umid": "UMID identifier"}


def clean_wav(path: str, options: CleanOptions) -> list[str]:
    size = os.path.getsize(path)
    with open(path, "rb") as fh:
        hdr = fh.read(12)
        if len(hdr) < 12 or hdr[8:12] != b"WAVE" or hdr[:4] not in (b"RIFF", b"RF64"):
            raise SkipFile("not a valid WAV file")
        if hdr[:4] == b"RF64":
            raise SkipFile("RF64 (>4 GB) WAV not supported")
        riff_end = min(size, 8 + struct.unpack("<I", hdr[4:8])[0])
        chunks: list[tuple[bytes, int, int]] = []  # fourcc, offset, total_len (incl header/pad)
        pos = 12
        while pos + 8 <= riff_end:
            fh.seek(pos)
            ch = fh.read(8)
            fourcc, csize = ch[:4], struct.unpack("<I", ch[4:8])[0]
            total = 8 + csize + (csize & 1)
            if pos + 8 + csize > size:
                raise SkipFile("truncated WAV chunk")
            sub = b""
            if fourcc == b"LIST":
                sub = fh.read(4)
            chunks.append((fourcc + sub, pos, min(total, size - pos)))
            pos += total
    keep, removed = [], []
    for tag, off, ln in chunks:
        fourcc = tag[:4]
        if fourcc in _WAV_KEEP or (fourcc == b"LIST" and tag[4:8] == b"adtl"):
            keep.append((off, ln))
        else:
            removed.append(_WAV_NAMES.get(fourcc, f"RIFF chunk {fourcc.decode('latin-1').strip()}"))
    if not any(t[:4] == b"data" for t, _, _ in chunks) or not any(t[:4] == b"fmt " for t, _, _ in chunks):
        raise SkipFile("WAV missing fmt/data chunk")
    if not removed:
        return []

    def write(tmp: str) -> None:
        body_len = 4 + sum(ln for _, ln in keep)
        with open(path, "rb") as src, open(tmp, "wb") as dst:
            dst.write(b"RIFF" + struct.pack("<I", body_len) + b"WAVE")
            for off, ln in keep:
                src.seek(off)
                remaining = ln
                while remaining:
                    block = src.read(min(remaining, 1 << 20))
                    if not block:
                        raise ValidationError("unexpected EOF")
                    dst.write(block)
                    remaining -= len(block)

    atomic_replace_with(path, write, _audio_validator(path), options)
    return removed


# ==========================================================================
# MP4 / M4A / MOV (in-place box neutralisation)
# ==========================================================================

_MP4_CONTAINERS = {b"moov", b"trak", b"mdia", b"minf", b"stbl", b"edts", b"dinf", b"udta", b"meta"}
_XMP_UUID = bytes.fromhex("BE7ACFCB97A942E89C71999491E3AFAC")


def _iter_boxes(fh, start: int, end: int):
    pos = start
    while pos + 8 <= end:
        fh.seek(pos)
        hdr = fh.read(8)
        if len(hdr) < 8:
            return
        size, btype = struct.unpack(">I4s", hdr)
        hlen = 8
        if size == 1:
            ext = fh.read(8)
            if len(ext) < 8:
                return
            size = struct.unpack(">Q", ext)[0]
            hlen = 16
        elif size == 0:
            size = end - pos
        if size < hlen or pos + size > end:
            return
        yield pos, size, hlen, btype
        pos += size


def _neutralise_box(fh, pos: int, size: int, hlen: int) -> None:
    """Turn a box into a zero-filled 'free' box of identical size."""
    fh.seek(pos + 4)  # the type field follows the 32-bit size for both header forms
    fh.write(b"free")
    fh.seek(pos + hlen)
    remaining = size - hlen
    zero = b"\0" * (1 << 16)
    while remaining > 0:
        k = min(remaining, len(zero))
        fh.write(zero[:k])
        remaining -= k


def _zero_box_times(fh, pos: int, hlen: int) -> bool:
    fh.seek(pos + hlen)
    vf = fh.read(4)
    if len(vf) < 4:
        return False
    version = vf[0]
    width = 8 if version == 1 else 4
    fh.seek(pos + hlen + 4)
    cur = fh.read(width * 2)
    if cur.strip(b"\0") == b"":
        return False
    fh.seek(pos + hlen + 4)
    fh.write(b"\0" * (width * 2))
    return True


def _mp4_patch(fh, file_size: int, removed: list[str]) -> None:
    def walk(start: int, end: int, parent: bytes, depth: int) -> None:
        if depth > 12:
            return
        for pos, size, hlen, btype in list(_iter_boxes(fh, start, end)):
            name = btype.decode("latin-1")
            if btype == b"uuid" and parent in (b"", b"moov"):
                fh.seek(pos + hlen)
                uid = fh.read(16)
                removed.append("XMP (uuid box)" if uid == _XMP_UUID else "vendor/C2PA uuid metadata box")
                _neutralise_box(fh, pos, size, hlen)
            elif parent == b"moov" and btype == b"meta":
                removed.append("QuickTime metadata (moov/meta: keys, location, device)")
                _neutralise_box(fh, pos, size, hlen)
            elif parent in (b"moov", b"trak") and btype == b"udta":
                walk(pos + hlen, pos + size, b"udta", depth + 1)
            elif parent == b"udta":
                if btype == b"chpl":
                    continue  # chapters
                removed.append(f"user data '{name}'" if btype != b"meta" else "iTunes/user tags (udta/meta)")
                _neutralise_box(fh, pos, size, hlen)
            elif btype in (b"mvhd", b"tkhd", b"mdhd") and parent in (b"moov", b"trak", b"mdia"):
                if _zero_box_times(fh, pos, hlen):
                    removed.append(f"creation/modification time ({name})")
            elif btype in (b"moov", b"trak", b"mdia"):
                walk(pos + hlen, pos + size, btype, depth + 1)
    walk(0, file_size, b"", 0)


def clean_mp4(path: str, options: CleanOptions) -> list[str]:
    with open(path, "rb") as fh:
        head = fh.read(12)
    if len(head) < 8 or head[4:8] not in (b"ftyp", b"moov", b"mdat", b"free", b"wide", b"skip", b"pnot"):
        raise SkipFile("not a valid MP4/QuickTime file")
    removed: list[str] = []

    # dry run on a read-only handle to see whether anything needs changing
    class _DryRun:
        def __init__(self, f):
            self.f = f

        def seek(self, *a):
            return self.f.seek(*a)

        def read(self, *a):
            return self.f.read(*a)

        def write(self, b):
            self.f.seek(len(b), 1)

    with open(path, "rb") as fh:
        _mp4_patch(_DryRun(fh), os.path.getsize(path), removed)
    if not removed:
        return []
    removed.clear()

    def patch(tmp: str) -> None:
        with open(tmp, "r+b") as fh:
            _mp4_patch(fh, os.path.getsize(tmp), removed)

    atomic_replace_with(path, patch, _audio_validator(path), options, copy_original_first=True)
    return _dedupe(removed)


# ==========================================================================
# Generic audio via mutagen
# ==========================================================================

def _audio_length(path: str) -> float | None:
    if mutagen is None:
        return None
    try:
        f = mutagen.File(path)
        if f is None or f.info is None:
            return None
        return float(getattr(f.info, "length", 0) or 0)
    except Exception:
        return None


def _audio_validator(original_path: str) -> Callable[[str], None]:
    orig_len = _audio_length(original_path)

    def validate(tmp: str) -> None:
        if mutagen is None or orig_len is None:
            return
        new_len = _audio_length(tmp)
        if new_len is None:
            raise ValidationError("cleaned media file is no longer readable")
        if abs(new_len - orig_len) > max(0.5, orig_len * 0.01):
            raise ValidationError("media duration changed after cleaning")
    return validate


def _describe_tags(f) -> list[str]:
    items: list[str] = []
    try:
        tags = f.tags
        if tags:
            keys = list(tags.keys())
            label = type(tags).__name__
            items.append(f"{label} tags ({len(keys)} fields)")
    except Exception:
        pass
    if getattr(f, "pictures", None):
        items.append(f"{len(f.pictures)} embedded picture(s)")
    return items


def clean_audio(path: str, options: CleanOptions) -> list[str]:
    ext = os.path.splitext(path)[1].lower()
    if ext == ".wav":
        return clean_wav(path, options)
    if ext in (".mp4", ".m4a", ".m4v", ".mov", ".m4b", ".3gp"):
        return clean_mp4(path, options)
    if mutagen is None:
        raise SkipFile("mutagen not installed")
    try:
        f = mutagen.File(path)
    except Exception as exc:
        raise SkipFile(f"unreadable media file: {exc}") from exc
    if f is None:
        raise SkipFile("unrecognised media format")
    removed = _describe_tags(f)
    has_apev2 = False
    has_id3v1 = False
    if ext == ".mp3":
        with open(path, "rb") as fh:
            fh.seek(0, 2)
            sz = fh.tell()
            if sz >= 128:
                fh.seek(-128, 2)
                has_id3v1 = fh.read(3) == b"TAG"
            fh.seek(max(0, sz - 32 - 128))
            has_apev2 = b"APETAGEX" in fh.read(32 + 128)
        if has_id3v1 and not any("ID3" in r for r in removed):
            removed.append("ID3v1 tag")
        if has_apev2:
            removed.append("APEv2 tag")
    if not removed:
        return []

    def strip(tmp: str) -> None:
        g = mutagen.File(tmp)
        if g is None:
            raise ValidationError("mutagen could not reopen temp copy")
        if ext == ".mp3":
            from mutagen.id3 import delete as id3_delete
            id3_delete(tmp, delete_v1=True, delete_v2=True)
            try:
                from mutagen.apev2 import delete as ape_delete
                ape_delete(tmp)
            except Exception:
                pass
            return
        if hasattr(g, "clear_pictures"):
            g.clear_pictures()
        if g.tags is not None:
            try:
                g.delete()
                return
            except Exception:
                g.tags.clear()
        g.save()

    atomic_replace_with(path, strip, _audio_validator(path), options, copy_original_first=True)
    return removed


# ==========================================================================
# SVG / HTML / XML (text based)
# ==========================================================================

_RE_CDATA = re.compile(rb"<!\[CDATA\[.*?\]\]>", re.S)
_RE_ANY_COMMENT = re.compile(rb"<!--.*?-->", re.S)


def _protect(data: bytes, pattern: re.Pattern) -> tuple[bytes, list[bytes]]:
    saved: list[bytes] = []

    def repl(m):
        saved.append(m.group(0))
        return b"\0MDCLEAN%d\0" % (len(saved) - 1)
    return pattern.sub(repl, data), saved


def _restore(data: bytes, saved: list[bytes]) -> bytes:
    return re.sub(rb"\0MDCLEAN(\d+)\0", lambda m: saved[int(m.group(1))], data)


def _decode_markup(data: bytes) -> bytes:
    if data.startswith((b"\xff\xfe", b"\xfe\xff")) or (len(data) > 1 and (data[0] == 0 or data[1] == 0)):
        raise SkipFile("UTF-16 markup is not supported")
    if b"\0" in data:
        raise SkipFile("binary data in markup file")
    return data


def _xml_parses(data: bytes) -> bool:
    try:
        ET.fromstring(data)
        return True
    except Exception:  # noqa: BLE001 - ParseError, unknown encodings, ... all mean "not parseable"
        return False


_XML_EXTS = (".xml", ".xaml", ".rss", ".atom", ".plist", ".gpx", ".kml")
_ATTR_VAL = rb'\s*=\s*(?:"[^"]*"|\'[^\']*\')'
_RE_TAG = re.compile(rb"<(?:[^>\"']|\"[^\"]*\"|'[^']*')*>")
_RE_XMP_BLOCK = re.compile(
    rb"<x:xmpmeta\b(?:[^>\"']|\"[^\"]*\"|'[^']*')*?/>|"
    rb"<x:xmpmeta\b(?:[^>\"']|\"[^\"]*\"|'[^']*')*?(?<!/)>.*?</x:xmpmeta\s*>",
    re.S | re.I,
)
_RE_RDF_BLOCK = re.compile(
    rb"<rdf:RDF\b(?:[^>\"']|\"[^\"]*\"|'[^']*')*?/>|"
    rb"<rdf:RDF\b(?:[^>\"']|\"[^\"]*\"|'[^']*')*?(?<!/)>.*?</rdf:RDF\s*>",
    re.S,
)
_RE_XML_SAFE_PI = re.compile(rb"^<\?(?:xml|xml-stylesheet|mso-application|xml-model)(?:[\s?]|$)", re.I)
_RE_XML_PI = re.compile(rb"<\?[\w.-]+.*?\?>", re.S)
_RE_XML_META_ATTR = re.compile(
    rb"\s+(?:(?:[\w.-]+:)?(?:generator|creator|author|lastModifiedBy|ai-generated|aiGenerated|ai_generated|"
    rb"generatedBy|aiSource|copilot[\w.-]*|msip_label[\w.-]*|data-generator|data-author|data-created)|"
    rb"c2pa:[\w.-]+)" + _ATTR_VAL,
    re.I,
)
_RE_SML_BLOCK = re.compile(
    rb"<(?:[\w.-]+:)?(DocumentProperties|CustomDocumentProperties|OfficeDocumentSettings)\b(?:[^>\"']|\"[^\"]*\"|'[^']*')*?/>|"
    rb"<(?:[\w.-]+:)?(DocumentProperties|CustomDocumentProperties|OfficeDocumentSettings)\b(?:[^>\"']|\"[^\"]*\"|'[^']*')*?(?<!/)>.*?</(?:[\w.-]+:)?\2\s*>",
    re.S,
)
_RE_SML_WORKBOOK = re.compile(
    rb"(<(?:[\w.-]+:)?ExcelWorkbook\b(?:[^>\"']|\"[^\"]*\"|'[^']*')*>)(.*?)(</(?:[\w.-]+:)?ExcelWorkbook\s*>)",
    re.S,
)
_RE_SML_WB_TRACK = re.compile(
    rb"<(?:[\w.-]+:)?(WindowHeight|WindowWidth|WindowTopX|WindowTopY|Build|LastAuthor|ExcelVersion)\b(?:[^>\"']|\"[^\"]*\"|'[^']*')*?/>|"
    rb"<(?:[\w.-]+:)?(WindowHeight|WindowWidth|WindowTopX|WindowTopY|Build|LastAuthor|ExcelVersion)\b(?:[^>\"']|\"[^\"]*\"|'[^']*')*?(?<!/)>.*?</(?:[\w.-]+:)?\2\s*>",
    re.S,
)


def _strip_tag_attrs(data: bytes, rx: re.Pattern) -> tuple[bytes, int]:
    if not rx.search(data):
        return data, 0
    total = 0

    def fix(m: re.Match) -> bytes:
        nonlocal total
        tag = m.group(0)
        if tag.startswith((b"<?", b"<!", b"</")) or b"=" not in tag:
            return tag
        new_tag, k = rx.subn(b"", tag)
        total += k
        return new_tag

    return _RE_TAG.sub(fix, data), total


def _strip_prefixed(data: bytes, prefix: bytes, removed: list[str], label: str) -> bytes:
    p = re.escape(prefix)
    n0 = len(data)
    # paired elements (non-nested), then self-closing ones
    data = re.sub(rb"<" + p + rb":([\w.-]+)\b(?:[^>\"']|\"[^\"]*\"|'[^']*')*?(?<!/)>.*?</" + p + rb":\1\s*>", b"", data, flags=re.S)
    data = re.sub(rb"<" + p + rb":[\w.-]+\b(?:[^>\"']|\"[^\"]*\"|'[^']*')*/>", b"", data)
    # attributes inside start tags only
    data, _ = _strip_tag_attrs(data, re.compile(rb"\s+" + p + rb":[\w.-]+" + _ATTR_VAL))
    if len(data) != n0:
        removed.append(label)
    # drop namespace declaration when prefix is no longer used
    if not re.search(rb"[<\s]" + p + rb":", data):
        data, _ = _strip_tag_attrs(data, re.compile(rb"\s+xmlns:" + p + _ATTR_VAL))
    return data


def clean_svg_bytes(data: bytes, deep: bool = True) -> tuple[bytes, list[str]]:
    removed: list[str] = []
    work, saved = _protect(data, _RE_CDATA)
    n = len(work)
    work = re.sub(rb"<metadata\b(?:[^>\"']|\"[^\"]*\"|'[^']*')*?/>|<metadata\b(?:[^>\"']|\"[^\"]*\"|'[^']*')*?(?<!/)>.*?</metadata\s*>", b"", work, flags=re.S | re.I)
    work = re.sub(rb"<svg:metadata\b(?:[^>\"']|\"[^\"]*\"|'[^']*')*?/>|<svg:metadata\b(?:[^>\"']|\"[^\"]*\"|'[^']*')*?(?<!/)>.*?</svg:metadata\s*>", b"", work, flags=re.S)
    work = _RE_XMP_BLOCK.sub(b"", work)
    work = _RE_RDF_BLOCK.sub(b"", work)
    if len(work) != n:
        removed.append("<metadata> / RDF / XMP block (creator, dates, license, tool)")
    n = len(work)
    work = _RE_ANY_COMMENT.sub(b"", work)
    if len(work) != n:
        removed.append("XML comments (generator / tool banners)")
    work = _strip_prefixed(work, b"sodipodi", removed, "Sodipodi editor data (docname, namedview)")
    work = _strip_prefixed(work, b"inkscape", removed, "Inkscape editor data (version, export paths, window)")
    work = _strip_prefixed(work, b"c2pa", removed, "C2PA content-credential metadata")
    # Illustrator private data blocks (i:pgf) and attributes
    n = len(work)
    work = re.sub(rb"<i:pgf\b[^>]*?(?<!/)>.*?</i:pgf\s*>|<i:pgf\b[^>]*/>", b"", work, flags=re.S)
    work = re.sub(rb"<(?:x|i):[\w.-]+\b[^>]*?/>", b"", work) if re.search(rb"xmlns:i\s*=\s*\"&ns_ai;\"", work) else work
    if len(work) != n:
        removed.append("Adobe Illustrator private data")
    if deep:
        work, k = _strip_tag_attrs(work, _RE_XML_META_ATTR)
        if k:
            removed.append("Generator/author/AI attributes")
    return _restore(work, saved), removed


_META_NAMES = (
    rb"author|generator|creator|publisher|copyright|owner|designer|reply-to|created|date|"
    rb"last-modified|lastmodified|revised|progid|originator|dc\.[\w.]+|dcterms\.[\w.]+|"
    rb"citation_author|article:author|og:updated_time|article:published_time|article:modified_time|"
    rb"ai-[\w.-]*|ai_[\w.-]*|x-ai-[\w.-]+|openai[\w.-]*|chatgpt[\w.-]*|claude[\w.-]*|"
    rb"anthropic[\w.-]*|copilot[\w.-]*|gemini[\w.-]*|c2pa[\w.-]*|llm[\w.-]*|"
    rb"credit|by|web_author|contact"
)
_RE_META = re.compile(rb"<meta\b(?=(?:[^>\"']|\"[^\"]*\"|'[^']*')*?\b(?:name|property|itemprop)\s*=\s*[\"']?(?:" + _META_NAMES + rb")[\"'\s/>])(?:[^>\"']|\"[^\"]*\"|'[^']*')*>\s*", re.I)
_RE_HTML_META_LINK = re.compile(
    rb"<link\b(?=(?:[^>\"']|\"[^\"]*\"|'[^']*')*?\b(?:rel|type)\s*=\s*[\"']?(?:[^\"'\s>]*?(?:c2pa|xmp|rdf\+xml)[^\"'\s>]*)[\"'\s/>])(?:[^>\"']|\"[^\"]*\"|'[^']*')*>\s*",
    re.I,
)
_RE_HTML_RAW = re.compile(rb"<(script|style|textarea|pre)\b.*?</\1\s*>", re.S | re.I)
_RE_MSO_PROPS = re.compile(rb"<!--\[if[^\]]*\]>(?:(?!<!\[endif\]-->).)*?(?:o:DocumentProperties|o:OfficeDocumentSettings|w:WordDocument)(?:(?!<!\[endif\]-->).)*?<!\[endif\]-->\s*", re.S | re.I)


def clean_html_bytes(data: bytes, deep: bool = True) -> tuple[bytes, list[str]]:
    removed: list[str] = []
    work, saved = _protect(data, _RE_HTML_RAW)
    n = len(work)
    work = _RE_MSO_PROPS.sub(b"", work)
    if len(work) != n:
        removed.append("Office document properties block (author, company, edit time)")
    n = len(work)
    work = _RE_XMP_BLOCK.sub(b"", work)
    work = _RE_RDF_BLOCK.sub(b"", work)
    work = _RE_HTML_META_LINK.sub(b"", work)
    if len(work) != n:
        removed.append("Embedded XMP/RDF/C2PA metadata")
    metas = _RE_META.findall(work)
    if metas:
        work = _RE_META.sub(b"", work)
        names = []
        for m in metas:
            mm = re.search(rb"(?:name|property|itemprop)\s*=\s*[\"']?([^\"'\s>]+)", m, re.I)
            names.append(mm.group(1).decode("latin-1") if mm else "meta")
        removed.append("<meta> tags: " + ", ".join(sorted(set(names))))
    n = len(work)
    work = re.sub(rb"<!--(?!\[if|<!\[endif|\s*\[endif).*?-->", b"", work, flags=re.S)
    if len(work) != n:
        removed.append("HTML comments")
    return _restore(work, saved), removed


def clean_xml_bytes(data: bytes, deep: bool = True) -> tuple[bytes, list[str]]:
    removed: list[str] = []
    work, saved = _protect(data, _RE_CDATA)

    # Excel 2003 SpreadsheetML (.xml) metadata blocks
    is_spreadsheetml = (
        b"urn:schemas-microsoft-com:office:spreadsheet" in work
        or re.search(rb'<\?mso-application\s+progid\s*=\s*["\']Excel\.Sheet["\']', work, re.I) is not None
    )
    if is_spreadsheetml:
        n = len(work)
        work = _RE_SML_BLOCK.sub(b"", work)
        if len(work) != n:
            removed.append("Excel SpreadsheetML document properties & office settings")
        n = len(work)
        work = _RE_SML_WORKBOOK.sub(
            lambda m: m.group(1) + _RE_SML_WB_TRACK.sub(b"", m.group(2)) + m.group(3),
            work,
        )
        if len(work) != n:
            removed.append("Excel SpreadsheetML workbook window/build tracking")

    n = len(work)
    work = _RE_ANY_COMMENT.sub(b"", work)
    if len(work) != n:
        removed.append("XML comments")

    n = len(work)
    work = _RE_XMP_BLOCK.sub(b"", work)
    work = _RE_RDF_BLOCK.sub(b"", work)
    if len(work) != n:
        removed.append("Embedded XMP/RDF metadata")

    # Strip non-essential editor/generator processing instructions while preserving xml/stylesheet/mso-application
    pi_removed = False

    def _filter_pi(m: re.Match) -> bytes:
        nonlocal pi_removed
        pi = m.group(0)
        if _RE_XML_SAFE_PI.match(pi):
            return pi
        pi_removed = True
        return b""

    work = _RE_XML_PI.sub(_filter_pi, work)
    if pi_removed:
        removed.append("Editor/generator processing instructions")

    if deep:
        work = _strip_prefixed(work, b"inkscape", removed, "Inkscape editor metadata")
        work = _strip_prefixed(work, b"sodipodi", removed, "Sodipodi editor metadata")
        work = _strip_prefixed(work, b"c2pa", removed, "C2PA content-credential metadata")
        work, k = _strip_tag_attrs(work, _RE_XML_META_ATTR)
        if k:
            removed.append("Generator/author/AI metadata attributes")

    return _restore(work, saved), removed


def clean_markup(path: str, options: CleanOptions) -> list[str]:
    ext = os.path.splitext(path)[1].lower()
    data = read_bytes(path)
    if not data.strip():
        return []
    data = _decode_markup(data)
    xmlish = ext == ".svg" or ext in _XML_EXTS
    if ext == ".svg":
        if not _xml_parses(data):
            raise SkipFile("SVG is not well-formed XML; left untouched")
        new, removed = clean_svg_bytes(data, options.deep_clean_ai)
    elif ext in _XML_EXTS:
        if not _xml_parses(data):
            raise SkipFile("XML is not well-formed; left untouched")
        new, removed = clean_xml_bytes(data, options.deep_clean_ai)
    else:
        new, removed = clean_html_bytes(data, options.deep_clean_ai)
    if not removed or new == data:
        return []

    def validate(tmp: str) -> None:
        if xmlish and not _xml_parses(read_bytes(tmp)):
            raise ValidationError("cleaned markup is no longer well-formed")

    atomic_write_bytes(path, new, validate, options)
    return removed


# ==========================================================================
# ZIP archives (normalize timestamps, system, extra, comments; ZIP64 safe)
# ==========================================================================

_ZIP_NORM_DATE = (2000, 1, 1, 0, 0, 0)
_ZIP_METHODS = {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED, zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA}


def clean_zip(path: str, options: CleanOptions) -> list[str]:
    size = os.path.getsize(path)
    if size < 22:
        raise SkipFile("not a valid ZIP file")
    with open(path, "rb") as fh:
        head = fh.read(4)
    if head not in (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"):
        raise SkipFile("ZIP has prepended data (self-extractor?); left untouched")
    try:
        z = zipfile.ZipFile(path, "r")
    except zipfile.BadZipFile as exc:
        raise SkipFile(f"not a valid ZIP file: {exc}") from exc

    with z:
        infos = z.infolist()
        if any(i.flag_bits & 0x1 for i in infos):
            raise SkipFile("encrypted ZIP archive; left untouched")
        if any(i.compress_type not in _ZIP_METHODS for i in infos):
            raise SkipFile("ZIP uses an unsupported compression method; left untouched")
        if len({i.filename for i in infos}) != len(infos):
            raise SkipFile("ZIP contains duplicate entry names; left untouched")
        removed: list[str] = []
        if z.comment:
            removed.append("archive comment")
        entry_comments = sum(1 for i in infos if i.comment)
        if entry_comments:
            removed.append(f"{entry_comments} per-file comment(s)")
        if any(i.date_time != _ZIP_NORM_DATE for i in infos):
            removed.append("ZIP entry timestamps normalized to 2000-01-01")
        if any(i.create_system != 0 for i in infos):
            removed.append("ZIP creator OS metadata")
        if any(i.extra for i in infos):
            removed.append("ZIP extra fields (extended timestamps/UID/GID)")
        if not removed:
            return []
        orig = [(i.filename, i.CRC, i.file_size, i.compress_type) for i in infos]

    def write(tmp: str) -> None:
        with zipfile.ZipFile(path, "r") as src, zipfile.ZipFile(tmp, "w", allowZip64=True) as dst:
            dst.comment = b""
            for info in src.infolist():
                zi = zipfile.ZipInfo(info.filename, _ZIP_NORM_DATE)
                zi.compress_type = info.compress_type
                zi.external_attr = info.external_attr
                zi.create_system = 0
                zi.extra = b""
                zi.comment = b""
                if info.is_dir():
                    dst.writestr(zi, b"")
                else:
                    force_z64 = info.file_size >= 0xFFFFFFFF or info.compress_size >= 0xFFFFFFFF
                    with src.open(info, "r") as r, dst.open(zi, "w", force_zip64=force_z64) as w:
                        shutil.copyfileobj(r, w, 1 << 20)

    def validate(tmp: str) -> None:
        with zipfile.ZipFile(tmp, "r") as zchk:
            bad = zchk.testzip()
            if bad is not None:
                raise ValidationError(f"CRC mismatch in {bad}")
            after = [(i.filename, i.CRC, i.file_size, i.compress_type) for i in zchk.infolist()]
            if after != orig:
                raise ValidationError("ZIP entry table changed")
            if zchk.comment:
                raise ValidationError("archive comment still present")

    atomic_replace_with(path, write, validate, options)
    return removed


def _dedupe(items: list[str]) -> list[str]:
    seen, out = {}, []
    for it in items:
        seen[it] = seen.get(it, 0) + 1
    for it, c in seen.items():
        out.append(it if c == 1 else f"{it} ×{c}")
    return out
