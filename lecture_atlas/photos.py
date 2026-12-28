import hashlib
import re
from pathlib import Path

MAX_PHOTOS_PER_LECTURE = 20
MAX_LONG_SIDE = 2000
MAX_PIXELS = 100_000_000
JPEG_QUALITY = "90"

PHOTO_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif")
PHOTO_ID_RE = re.compile(r"^[0-9a-f]{32}$")
PHOTO_NAME_RE = re.compile(r"^[0-9a-f]{32}\.jpg$")


def is_safe_photo_id(photo_id: str | None) -> bool:
    return isinstance(photo_id, str) and bool(PHOTO_ID_RE.fullmatch(photo_id))


def is_safe_photo_name(filename: str | None) -> bool:
    return isinstance(filename, str) and bool(PHOTO_NAME_RE.fullmatch(filename))


def _unreadable_error(source: Path, detail: str = "") -> ValueError:
    suffix = source.suffix.lower()
    if suffix in (".heic", ".heif"):
        return ValueError(
            f"Could not open “{source.name}”. HEIC photos may need an extra system package on this computer."
        )
    if detail:
        return ValueError(f"Could not open “{source.name}”: {detail}")
    return ValueError(f"Could not open “{source.name}”. Choose a readable JPEG, PNG, WebP or HEIC photo.")


def _target_size(width: int, height: int) -> tuple[int, int]:
    long_side = max(width, height)
    if long_side <= MAX_LONG_SIDE:
        return width, height
    scale = MAX_LONG_SIDE / long_side
    return max(1, round(width * scale)), max(1, round(height * scale))


def save_normalized_jpeg(source: Path, destination: Path) -> str:
    """Decode an image with GdkPixbuf, apply orientation, cap at 2000 px, and save a metadata-free JPEG."""
    if not source.is_file():
        raise ValueError(f"Could not find “{source.name}”. Choose a local photo file.")

    import gi

    gi.require_version("GdkPixbuf", "2.0")
    from gi.repository import GdkPixbuf, GLib

    try:
        fmt, info_w, info_h = GdkPixbuf.Pixbuf.get_file_info(str(source))
    except GLib.Error as error:
        raise _unreadable_error(source, "the file is broken or not a supported photo.") from error

    if fmt is None or info_w <= 0 or info_h <= 0:
        raise _unreadable_error(source, "the file is broken or not a supported photo.")
    if info_w * info_h > MAX_PIXELS:
        raise ValueError(f"“{source.name}” is too large to open safely.")

    try:
        pixbuf = GdkPixbuf.Pixbuf.new_from_file(str(source))
    except GLib.Error as error:
        raise _unreadable_error(source, "the file is broken or not a supported photo.") from error

    oriented = pixbuf.apply_embedded_orientation()
    if oriented is not None:
        pixbuf = oriented

    width, height = pixbuf.get_width(), pixbuf.get_height()
    if width <= 0 or height <= 0:
        raise _unreadable_error(source, "the photo has no visible image data.")

    target_w, target_h = _target_size(width, height)
    if pixbuf.get_has_alpha():
        # Flatten transparent note images onto white so dark ink stays readable in JPEG.
        flat = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, target_w, target_h)
        flat.fill(0xFFFFFFFF)
        pixbuf.composite(
            flat,
            0,
            0,
            target_w,
            target_h,
            0.0,
            0.0,
            target_w / width,
            target_h / height,
            GdkPixbuf.InterpType.BILINEAR,
            255,
        )
        out = flat
    elif (target_w, target_h) != (width, height):
        out = pixbuf.scale_simple(target_w, target_h, GdkPixbuf.InterpType.BILINEAR)
        if out is None:
            raise _unreadable_error(source, "resizing the photo failed.")
    else:
        out = pixbuf

    try:
        # GdkPixbuf JPEG savev writes pixel data only, stripping EXIF/XMP/IPTC/GPS metadata.
        saved = out.savev(str(destination), "jpeg", ["quality"], [JPEG_QUALITY])
        if not saved:
            raise ValueError(f"Could not save a local copy of “{source.name}”.")
        digest = hashlib.sha256()
        with destination.open("rb") as handle:
            while chunk := handle.read(65536):
                digest.update(chunk)
        return digest.hexdigest()
    except GLib.Error as error:
        destination.unlink(missing_ok=True)
        raise ValueError(f"Could not save a local copy of “{source.name}”.") from error
    except BaseException:
        destination.unlink(missing_ok=True)
        raise
