"""Check download headers and estimate image fidelity.

Google Photos can return a full-size JPEG preview named DSC0001.ARW.jpg.
Other previews may have a long edge of about 1600 pixels and no EXIF.
"""

from __future__ import annotations

import os
import re

from .state import STATUS_OK, STATUS_SUSPECT

# Google's album previews render at roughly this long-edge size.
DEFAULT_SUSPECT_MAX_EDGE = 1600

_TIFF = (b"II*\x00", b"MM\x00*")
_PANASONIC = (b"IIU\x00", b"MM\x00U")
_TIFF_EXTENSIONS = {
    ".3fr", ".arq", ".arw", ".dcr", ".dng", ".fff", ".gpr", ".kdc",
    ".mef", ".mos", ".nef", ".nrw", ".pef", ".sr2", ".srf", ".srw",
}
_RAW_PREFIXES = {
    **dict.fromkeys(_TIFF_EXTENSIONS, _TIFF),
    ".iiq": _TIFF + (b"IIII", b"MMMM"),
    ".mrw": (b"\x00MRM", b"\x00MRI"),
    ".orf": (b"IIRO", b"IIRS", b"MMOR", b"MMSR"),
    ".raf": (b"FUJIFILMCCD-RAW",),
    ".raw": _TIFF + _PANASONIC,
    ".rw2": _PANASONIC,
    ".rwl": _PANASONIC,
    ".x3f": (b"FOVb",),
}
_RAW_EXTENSIONS = _RAW_PREFIXES.keys() | {".cr2", ".cr3", ".crw"}
_PREVIEW_EXTENSIONS = {".jpg", ".jpeg", ".webp", ".png", ".heic", ".heif", ".avif"}
_ERROR_TEXT = re.compile(
    rb"(?:[45]\d\d|error|forbidden|unauthorized|access denied|not found|"
    rb"too many requests|bad gateway|internal server error|service unavailable)\b",
    re.IGNORECASE,
)


def is_raw_filename(filename: str) -> bool:
    """Return whether the final extension names a supported camera RAW format."""
    return os.path.splitext(filename)[1].lower() in _RAW_EXTENSIONS


def raw_source_name(filename: str) -> str | None:
    """Recover the camera filename from a RAW name or a named preview."""
    if is_raw_filename(filename):
        return filename
    stem, ext = os.path.splitext(filename)
    if ext.lower() not in _PREVIEW_EXTENSIONS:
        return None
    # Duplicate downloads can also be named DSC0001.ARW (1).jpg.
    stem = re.sub(r" ?\(\d+\)$", "", stem)
    return stem if is_raw_filename(stem) else None


def is_raw_preview(filename: str) -> bool:
    """Recognize a rendered image named after a RAW file, e.g. DSC0001.ARW.jpg."""
    return not is_raw_filename(filename) and raw_source_name(filename) is not None


def _matches_raw_header(header: bytes, ext: str) -> bool:
    if len(header) < 8:
        return False
    if ext == ".cr2":
        return header.startswith(_TIFF) and header[8:12] == b"CR\x02\x00"
    if ext == ".cr3":
        return header[4:12] == b"ftypcrx "
    if ext == ".crw":
        return header.startswith((b"II", b"MM")) and header[6:14] == b"HEAPCCDR"
    if ext == ".raw" and header[25:32] == b"ARECOYK":  # Kyocera Contax N
        return True
    return header.startswith(_RAW_PREFIXES[ext])


def validate_media_header(header: bytes, filename: str) -> None:
    """Reject empty downloads, common error responses and mislabeled RAW files.

    A signature cannot prove completeness or distinguish most TIFF-based RAW
    files from ordinary TIFF images. Other media need no specific signature.
    """
    body = header.lstrip().removeprefix(b"\xef\xbb\xbf").lstrip()
    if not body:
        raise ValueError("empty download")
    if body.startswith((b"<", b"{", b"[", b")]}'")) or _ERROR_TEXT.match(body):
        raise ValueError("download returned HTML, JSON or an error instead of media")

    ext = os.path.splitext(filename)[1].lower()
    if ext in _RAW_EXTENSIONS and not _matches_raw_header(header, ext):
        raise ValueError(f"download does not match the expected {ext} RAW header")


def classify_fidelity(
    width: int | None,
    height: int | None,
    has_exif: bool | None,
    *,
    max_edge: int = DEFAULT_SUSPECT_MAX_EDGE,
) -> str:
    """Return ``ok`` or ``suspect`` for a downloaded image.

    Suspect only when we are confident: both dimensions are known and the long
    edge is <= ``max_edge`` AND EXIF is known-absent. Unknown dimensions or
    unknown EXIF never produce a false suspect.
    """
    if width is None or height is None:
        return STATUS_OK
    long_edge = max(width, height)
    if long_edge <= max_edge and has_exif is False:
        return STATUS_SUSPECT
    return STATUS_OK


def read_image_meta(path: str) -> tuple[int | None, int | None, bool | None]:
    """Return ``(width, height, has_exif)`` for an image file.

    Any value may be ``None`` when it cannot be determined (non-image file,
    unsupported codec, or Pillow not installed).
    """
    try:
        from PIL import Image  # lazy: keeps the package importable without Pillow
    except Exception:
        return (None, None, None)

    try:
        with Image.open(path) as img:
            width, height = img.size
            has_exif: bool | None
            try:
                exif = img.getexif()
                has_exif = bool(exif and len(exif) > 0)
            except Exception:
                has_exif = None
            return (width, height, has_exif)
    except Exception:
        return (None, None, None)
