"""Bound the work needed to turn QQ attachments into provider inputs."""
import asyncio
import base64
import io
import math
import threading
from contextlib import contextmanager

from PIL import Image


# Keep the processed image budget separate from the download limit.
MAX_BYTES = 16 * 1024 * 1024
MAX_SOURCE_BYTES = 32 * 1024 * 1024
# Enough for an 8192 × 8192 original without disabling Pillow's own guard.
MAX_SOURCE_PIXELS = 70_000_000
MAX_SOURCE_EDGE = 32_768
MAX_PIXELS = 24_000_000
NAI_SIZES = ((1024, 1536), (1472, 1472), (1536, 1024))
QUESTION_FORMATS = ("PNG", "JPEG", "WEBP", "GIF")
# Do not queue large downloaded buffers. A cancelled asyncio.to_thread call
# can still be decoding in the background, so also serialize actual decoders.
IMAGE_SLOT = asyncio.Lock()
_DECODE_LOCK = threading.Lock()
_ORIENTATION = {
    2: Image.Transpose.FLIP_LEFT_RIGHT, 3: Image.Transpose.ROTATE_180,
    4: Image.Transpose.FLIP_TOP_BOTTOM, 5: Image.Transpose.TRANSPOSE,
    6: Image.Transpose.ROTATE_270, 7: Image.Transpose.TRANSVERSE,
    8: Image.Transpose.ROTATE_90,
}


class _InputError(ValueError):
    pass


class _Oversize(Exception):
    pass


class _Output(io.BytesIO):
    def __init__(self, budget):
        super().__init__()
        self.budget = budget

    def write(self, block):
        if self.tell() + len(block) > self.budget:
            raise _Oversize
        return super().write(block)


@contextmanager
def _source(data, formats):
    if len(data) > MAX_SOURCE_BYTES:
        raise _InputError("图片超过 32 MiB，请压缩后重发。")
    try:
        with io.BytesIO(data) as stream, Image.open(stream, formats=formats) as image:
            if image.width * image.height > MAX_SOURCE_PIXELS:
                raise _InputError("图片超过 7000 万像素，请缩小后重发。")
            if max(image.size) > MAX_SOURCE_EDGE:
                raise _InputError("图片单边超过 32768 像素，请缩小后重发。")
            yield image
    except _InputError:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning, MemoryError) as exc:
        raise _InputError("图片过大，请缩小后重发。") from exc
    except (OSError, SyntaxError, ValueError, TypeError, IndexError, OverflowError) as exc:
        raise _InputError("图片读取失败，请重新附图。") from exc


def _fit(size, pixels):
    width, height = size
    if width * height <= pixels:
        return size
    scale = math.sqrt(pixels / (width * height))
    return max(1, int(width * scale)), max(1, int(height * scale))


def _render(source, size):
    """Reduce before copying or rotating a large raster, then remove metadata."""
    if source.format == "JPEG" and size != source.size:
        # Let libjpeg downsample during decoding when a smaller DCT is possible.
        source.draft(source.mode, size)
    orientation = source.getexif().get(274)
    source.load()
    image = source
    if image.size != size:
        if image.mode in ("P", "1") or "transparency" in image.info:
            image = image.convert("RGBA" if "transparency" in image.info else "RGB")
        elif image.mode.startswith("I;16"):
            image = image.convert("I")
        image = image.resize(size, Image.Resampling.LANCZOS, reducing_gap=2.0)
    if orientation in _ORIENTATION:
        image = image.transpose(_ORIENTATION[orientation])
    if image.mode not in ("1", "L", "LA", "P", "RGB", "RGBA", "I", "I;16"):
        image = image.convert("RGB")
    if image is source:
        image = source.copy()
    transparency = image.info.get("transparency")
    image.info.clear()
    if transparency is not None and image.mode in ("1", "L", "P", "RGB", "I", "I;16"):
        image.info["transparency"] = transparency
    return image


def _png(image, budget):
    """Fit the encoded PNG as well as its pixel count. Never trim the byte stream."""
    # An incompressible 24 MP photo can be much bigger as PNG than as JPEG.
    # Retry from the rendered image to avoid compounding resampling artifacts.
    target = image.size
    for step in range(5):
        candidate = image
        try:
            if target != image.size:
                candidate = _render(image, target)
            with _Output(budget) as output:
                candidate.save(output, format="PNG")
                return output.getvalue()
        except _Oversize:
            # Final fallback leaves room for four bytes per pixel and PNG framing.
            pixels = budget // 5 if step == 3 else min(budget * 2, target[0] * target[1] * 16 // 25)
            target = _fit(image.size, pixels)
        finally:
            if candidate is not image:
                candidate.close()
    raise _InputError("图片压缩后仍过大，请缩小后重发。")


def _prepared_png(source, budget):
    image = _render(source, _fit(source.size, MAX_PIXELS))
    source.close()
    try:
        return _png(image, budget)
    finally:
        image.close()


def question_image(data, budget):
    """Send small attachments as-is. Never silently flatten an animation."""
    with _DECODE_LOCK, _source(data, QUESTION_FORMATS) as source:
        if source.width * source.height <= MAX_PIXELS and len(data) <= budget:
            return source.format.lower(), data
        if getattr(source, "is_animated", False):
            raise _InputError("动图过大，请改发静态图片。")
        return "png", _prepared_png(source, budget)


def encode_image(data):
    """NovelAI uses a fixed canvas, including for large photos and screenshots."""
    with _DECODE_LOCK, _source(data, None) as source:
        ratio = source.width / source.height
        width, height = min(NAI_SIZES, key=lambda wh: abs(math.log(ratio * wh[1] / wh[0])))
        factor = min(width / source.width, height / source.height)
        target = (max(1, round(source.width * factor)), max(1, round(source.height * factor)))
        rotate = source.getexif().get(274) in (5, 6, 7, 8)
        image = _render(source, target)
        source.close()
        if rotate:
            width, height = height, width
        try:
            with Image.new("RGB", (width, height)) as canvas, image.convert("RGBA") as fitted:
                canvas.paste(fitted, ((width - fitted.width) // 2, (height - fitted.height) // 2), fitted)
                with io.BytesIO() as output:
                    canvas.save(output, format="PNG")
                    return base64.b64encode(output.getvalue()).decode("ascii")
        finally:
            image.close()
