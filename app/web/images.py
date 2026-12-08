"""Shrinks author-supplied images before they are stored.

Full-size phone photos and screenshots bloat the EPUB and the memory needed to
export it. Nothing here needs more than an e-reader page's worth of pixels.
"""
import io
import os
import threading
from typing import Tuple

from PIL import Image, ImageOps

# Limit the area, not just the longest side, so the small text in very wide
# infographics stays readable.
MAX_IMAGE_SIDE = int(os.environ.get("MAX_IMAGE_SIDE", "2400"))
MAX_STORED_PIXELS = int(os.environ.get("MAX_STORED_PIXELS", str(1600 * 1600)))
# Decoding needs up to 4 bytes per pixel, so this bounds memory at ~200 MB.
MAX_IMAGE_PIXELS = int(os.environ.get("MAX_IMAGE_PIXELS", "50000000"))
JPEG_QUALITY = 88
# Opaque PNGs above this size are usually photos or illustrations, which JPEG
# stores far smaller.
PNG_PHOTO_BYTES = 300 * 1024

_EXTENSIONS = {"JPEG": ".jpg", "PNG": ".png", "GIF": ".gif", "WEBP": ".webp"}
_READABLE = ["JPEG", "PNG", "GIF", "WEBP", "BMP"]

# One decode at a time: the production server has 1 GB of RAM.
_decode_lock = threading.Lock()


class InvalidImage(Exception):
    """The bytes are not an image we can read."""


class ImageTooLarge(Exception):
    """The image has more pixels than the server can safely decode."""


def _encode(im: Image.Image, fmt: str, icc) -> bytes:
    out = io.BytesIO()
    # Full colour resolution (subsampling=0) keeps coloured text crisp. PNG uses
    # the default effort: "optimize" took 18 s per image on the small server.
    options = {"quality": JPEG_QUALITY, "subsampling": 0, "optimize": True} if fmt == "JPEG" else {}
    if icc:
        options["icc_profile"] = icc
    im.save(out, fmt, **options)
    return out.getvalue()


def shrink_image(data: bytes) -> Tuple[bytes, str]:
    """Returns (bytes, extension) for storing, within the stored-size limits.

    JPEG and PNG that are already small come back untouched, as do animations.
    WebP and BMP become PNG or JPEG because many e-readers can't show them.
    """
    with _decode_lock:
        try:
            im = Image.open(io.BytesIO(data), formats=_READABLE)
            fmt = im.format
            if im.width * im.height > MAX_IMAGE_PIXELS:
                raise ImageTooLarge()
            if getattr(im, "is_animated", False) and fmt in _EXTENSIONS:
                return data, _EXTENSIONS[fmt]
            if im.mode.startswith(("I", "F")) and fmt in _EXTENSIONS:
                return data, _EXTENSIONS[fmt]  # 16-bit greyscale: converting would wash it out
            icc = im.info.get("icc_profile")
            scale = min(1.0, MAX_IMAGE_SIDE / max(im.size), (MAX_STORED_PIXELS / (im.width * im.height)) ** 0.5)
            needs_resize = scale < 1.0
            target = (max(1, round(im.width * scale)), max(1, round(im.height * scale)))
            if fmt == "JPEG":
                # Decodes at reduced size where possible, saving memory
                im.draft("RGB", target)
            im.load()
            rotated = im.getexif().get(0x0112, 1) != 1
            im = ImageOps.exif_transpose(im)
            if rotated and (im.width > im.height) != (target[0] > target[1]):
                target = target[::-1]

            if im.mode == "RGBA" and im.getchannel("A").getextrema()[0] == 255:
                im = im.convert("RGB")  # transparency layer present but unused
            has_alpha = im.mode in ("RGBA", "LA", "PA") or "transparency" in im.info
            if im.mode == "CMYK":
                icc = None  # a CMYK profile is wrong for the RGB result
            if needs_resize or fmt not in ("PNG", "GIF") or im.mode not in ("P", "1", "L", "RGB", "RGBA"):
                im = im.convert("RGBA" if has_alpha else ("L" if im.mode == "L" else "RGB"))
            if needs_resize:
                im.thumbnail(target, Image.LANCZOS)

            if fmt == "JPEG":
                result, ext = _encode(im, "JPEG", icc), ".jpg"
            else:
                result, ext = _encode(im, "PNG", icc), ".png"
                if not has_alpha and len(result) > PNG_PHOTO_BYTES:
                    # Only for photos: diagrams and text stay sharp as PNG,
                    # and compress well enough that JPEG can't halve them.
                    jpeg = _encode(im.convert("RGB"), "JPEG", icc if im.mode == "RGB" else None)
                    if len(jpeg) < len(result) / 2:
                        result, ext = jpeg, ".jpg"
        except (ImageTooLarge, MemoryError):
            raise ImageTooLarge()
        except Image.DecompressionBombError:
            raise ImageTooLarge()
        except Exception as e:
            raise InvalidImage(str(e))

    keep_original = fmt in ("JPEG", "PNG", "GIF") and not needs_resize and not rotated
    if keep_original and len(result) >= len(data) * 0.8:
        return data, _EXTENSIONS[fmt]  # not worth re-encoding
    return result, ext
