#!/usr/bin/env python3
# Crop from the oriented original, not from an already resized overview.
import io
import math
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from PIL import Image, ImageCms, ImageDraw, ImageEnhance, ImageOps

from . import ledger

RAW_SUFFIXES = (".arw", ".dng", ".cr2", ".nef", ".raf", ".rw2", ".orf", ".srw", ".pef")
PILLOW_SUFFIXES = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tif", ".tiff", ".ppm")
ROTATE_ANGLES = (0, 90, 180, 270)
ISOLATE_BG = (229, 229, 229)
ISOLATE_FRAME_COLOR = (220, 30, 30)
ISOLATE_FRAME_WIDTH = 2
BOX_COLORS = ((220, 30, 30), (20, 95, 220), (16, 150, 60), (190, 30, 170), (225, 120, 10))


@dataclass
class Variant:
    name: str
    box: tuple = (0.0, 0.0, 1.0, 1.0)
    long_edge: int = 0
    scale: float = 1.0
    contrast: float = 1.0
    sharpen: float = 1.0
    quality: int = 90
    rotate: int = 0
    grid: int = 0
    isolate: bool = False
    pad: int = 28
    draw_boxes: tuple = ()


PRESETS = {
    "full": [Variant("full_1568", long_edge=1568), Variant("full_2048", long_edge=2048), Variant("full_native")],
    "provider": [Variant("full_1568", long_edge=1568), Variant("full_2048", long_edge=2048)],
    "quads": [Variant("quad_tl", (0, 0, 0.5, 0.5)), Variant("quad_tr", (0.5, 0, 1, 0.5)), Variant("quad_bl", (0, 0.5, 0.5, 1)), Variant("quad_br", (0.5, 0.5, 1, 1))],
    "bands": [Variant("band_top", (0, 0, 1, 0.4)), Variant("band_mid", (0, 0.3, 1, 0.7)), Variant("band_bot", (0, 0.6, 1, 1))],
    "centre": [Variant("centre_2x", (0.25, 0.2, 0.85, 0.8), scale=2.0, contrast=1.1, sharpen=1.2)],
    "auto": [
        Variant("full_1568", long_edge=1568),
        Variant("full_2048", long_edge=2048),
        Variant("quad_tl", (0, 0, 0.5, 0.5)),
        Variant("quad_tr", (0.5, 0, 1, 0.5)),
        Variant("quad_bl", (0, 0.5, 0.5, 1)),
        Variant("quad_br", (0.5, 0.5, 1, 1)),
    ],
}

EXIF_KEYS = {
    271: "make",
    272: "model",
    42036: "lens",
    33437: "f_number",
    33434: "exposure",
    34855: "iso",
    37386: "focal_length",
    36867: "date_taken",
    306: "date_modified",
    274: "orientation",
    37377: "shutter_apex",
    37378: "aperture",
}


def _rational(value):
    try:
        return round(float(value), 4)
    except (TypeError, ValueError):
        return str(value)


def _gps_decimal(coord, ref):
    try:
        degrees, minutes, seconds = [float(x) for x in coord]
    except (TypeError, ValueError, IndexError):
        return None
    value = degrees + minutes / 60 + seconds / 3600
    if str(ref).upper() in ("S", "W"):
        value = -value
    return round(value, 6)


def open_image(path):
    path = Path(path)
    if not path.is_file():
        raise ValueError(f"cannot read {path}: no such file")
    if path.stat().st_size == 0:
        raise ValueError(f"cannot read {path.name}: the file is empty")
    if path.suffix.lower() in RAW_SUFFIXES:
        return _open_raw(path)
    try:
        return Image.open(path)
    except Exception:
        pass
    try:
        import pillow_heif

        pillow_heif.register_heif_opener()
    except ImportError:
        if path.suffix.lower() in PILLOW_SUFFIXES:
            raise ValueError(f"cannot read {path.name}: Pillow could not decode it, so the file is damaged or not really an image.")
        raise ValueError(f'cannot read {path.name}: Pillow has no reader for {path.suffix or "this format"}. For HEIC/AVIF install pillow-heif; otherwise convert the file to JPEG or PNG.')
    try:
        return Image.open(path)
    except Exception as exc:
        raise ValueError(f"cannot read {path.name}: {exc}")


def _open_raw(path):
    try:
        import rawpy
    except ImportError:
        raise ValueError(f"cannot read {path.name}: it is a raw file and rawpy is not installed. Install rawpy, or export a JPEG/PNG from the raw first.")
    # A raw thumbnail is not the original resolution needed for detail crops.
    with rawpy.imread(str(path)) as raw:
        return Image.fromarray(raw.postprocess(use_camera_wb=True)).convert("RGB")


def _scale_16bit(image):
    # Pillow decodes 16-bit grayscale PNGs as mode "I" (values 0..65535) and 16-bit TIFFs as
    # "I;16*", and convert("RGB") clips both at 255 instead of scaling, turning them solid white.
    # For "I" and "F" modes, Pillow's point() evaluates the lambda symbolically, so expressions must
    # stay purely linear (no bitwise shifts, int(), or min/max).
    if image.mode in ("I;16", "I;16L", "I;16B", "I;16N"):
        return image.point(lambda x: x * (1.0 / 256.0), "L")
    if image.mode == "I":
        lo, hi = image.getextrema()
        if lo >= 0 and hi <= 255:
            return image.convert("L")
        if lo >= 0 and hi <= 65535:
            return image.point(lambda x: x * (1.0 / 256.0), "L")
        span = hi - lo
        if span <= 0:
            return Image.new("L", image.size, 0)
        return image.point(lambda x: (x - lo) * (255.0 / span), "L")
    if image.mode == "F":
        lo, hi = image.getextrema()
        if lo >= 0.0 and hi <= 1.0:
            return image.point(lambda x: x * 255.0).convert("L")
        span = hi - lo
        if span <= 0:
            return Image.new("L", image.size, 0)
        return image.point(lambda x: (x - lo) * (255.0 / span)).convert("L")
    return image


def _apply_icc_to_srgb(image, profile_bytes):
    if not profile_bytes:
        return image.convert("RGB")
    try:
        src_profile = ImageCms.ImageCmsProfile(io.BytesIO(profile_bytes))
        dst_profile = ImageCms.createProfile("sRGB")
        # Keep L mode intact when the image is grayscale so grayscale ICC profiles match;
        # fall back to RGB conversion if the profile is damaged or its color space mismatches.
        source = image if image.mode in ("RGB", "CMYK", "LAB", "L") else image.convert("RGB")
        return ImageCms.profileToProfile(source, src_profile, dst_profile, outputMode="RGB")
    except (ImageCms.PyCMSError, OSError, ValueError):
        return image.convert("RGB")


def display_image(path):
    with open_image(path) as original:
        if getattr(original, "n_frames", 1) != 1:
            raise ValueError("animated or multipage images need explicit frame/page extraction first")
        image = ImageOps.exif_transpose(original)
        profile = original.info.get("icc_profile")
        image = _scale_16bit(image)
        alpha = image.convert("RGBA").getchannel("A") if ("A" in image.getbands() or "transparency" in image.info) else None
        image = _apply_icc_to_srgb(image, profile)
        if alpha is not None:
            background = Image.new("RGB", image.size, "white")
            background.paste(image, mask=alpha)
            image = background
        image.load()
        image.info.clear()
        return image


NORMALIZED_MARK = ".norm."


def upload_bytes(path, max_bytes=0):
    suffix = Path(path).suffix.lower()
    if suffix not in (".jpg", ".jpeg", ".png", ".webp", ".gif"):
        raise ValueError("send JPEG/PNG/WebP or a still GIF; use prep for raw, TIFF or HEIC input")
    if NORMALIZED_MARK in Path(path).name and suffix in (".jpg", ".jpeg", ".png"):
        # Thread snapshots are written already normalized as .jpg or .png. Re-encoding them on
        # every later turn would stack a generation of JPEG loss per turn and change the bytes
        # the model sees, so these files are sent exactly as stored.
        data = Path(path).read_bytes()
        if max_bytes and len(data) > max_bytes:
            raise ValueError(f"normalized image has {len(data)} bytes, limit {max_bytes}; use prep or crop before a paid call")
        return "image/png" if suffix == ".png" else "image/jpeg", data
    with display_image(path) as image:
        buffer = io.BytesIO()
        # WebP can be a plot or a photograph. Preserve it losslessly until the caller
        # has explicitly prepared a JPEG; no unreliable photo classifier here.
        format = "JPEG" if suffix in (".jpg", ".jpeg") else "PNG"
        image.save(buffer, format, **({"quality": 92} if format == "JPEG" else {}))
        data = buffer.getvalue()
        if max_bytes and len(data) > max_bytes:
            raise ValueError(f"normalized image has {len(data)} raw bytes, limit {max_bytes}; use prep or crop before a paid call")
        return "image/jpeg" if format == "JPEG" else "image/png", data


def probe(path):
    path = Path(path)
    with open_image(path) as image:
        width, height = image.size
        try:
            orientation = image.getexif().get(274)
        except Exception:
            orientation = None
        if orientation in (5, 6, 7, 8):
            width, height = height, width
        return {
            "path": str(path),
            "name": path.name,
            "format": image.format,
            "width": width,
            "height": height,
            "long_edge": max(width, height),
            "megapixels": round(width * height / 1e6, 2),
            "bytes": path.stat().st_size,
            "frames": getattr(image, "n_frames", 1),
            "exif": exif_summary(image),
        }


def exif_summary(image):
    out = {}
    try:
        exif = image.getexif()
    except Exception:
        return out
    if not exif:
        return out
    for key, name in EXIF_KEYS.items():
        if key in exif and exif[key] not in (None, ""):
            out[name] = _rational(exif[key])
    try:
        sub = exif.get_ifd(0x8769)
    except Exception:
        sub = {}
    if 36867 in sub:
        out["date_taken"] = str(sub[36867])
    if 33434 in sub and "exposure" not in out:
        out["exposure"] = str(sub[33434])
    if 33437 in sub and "f_number" not in out:
        out["f_number"] = _rational(sub[33437])
    if 34855 in sub and "iso" not in out:
        out["iso"] = _rational(sub[34855])
    if 37386 in sub and "focal_length" not in out:
        out["focal_length"] = _rational(sub[37386])
    try:
        gps = exif.get_ifd(0x8825)
    except Exception:
        gps = {}
    if gps and 2 in gps and 1 in gps:
        lat = _gps_decimal(gps.get(2), gps.get(1))
        lon = _gps_decimal(gps.get(4), gps.get(3))
        if lat is not None and lon is not None:
            out["gps"] = {"lat": lat, "lon": lon}
    return out


def crop_box(fractions, width, height):
    left, top, right, bottom = fractions
    box = (int(left * width), int(top * height), int(right * width), int(bottom * height))
    if box[2] <= box[0] or box[3] <= box[1]:
        raise ValueError("crop is smaller than one source pixel")
    return box


def _rotate_clockwise(image, degrees):
    if degrees == 90:
        return image.transpose(Image.Transpose.ROTATE_270)
    if degrees == 180:
        return image.transpose(Image.Transpose.ROTATE_180)
    if degrees == 270:
        return image.transpose(Image.Transpose.ROTATE_90)
    return image


def draw_grid(image, divisions):
    # Fractional coordinate overlay (origin top-left) so a model can read off exact --box regions
    # for a follow-up native crop from the unmodified original.
    width, height = image.size
    base = image.convert("RGBA")
    overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    line_w = max(1, round(max(width, height) / 1000))
    font_size = max(12, min(28, round(min(width, height) / 42)))
    show_bottom = height >= font_size * 4
    show_right = width >= font_size * 6
    for i in range(1, divisions):
        frac = i / divisions
        label = f"{frac:.2f}".rstrip("0").rstrip(".")
        x = round(frac * width)
        y = round(frac * height)
        # Dual-stroke line stays readable on both bright plots and dark photographs.
        draw.line([(x, 0), (x, height)], fill=(255, 255, 255, 115), width=line_w + 2)
        draw.line([(x, 0), (x, height)], fill=(20, 20, 20, 150), width=line_w)
        draw.line([(0, y), (width, y)], fill=(255, 255, 255, 115), width=line_w + 2)
        draw.line([(0, y), (width, y)], fill=(20, 20, 20, 150), width=line_w)
        # Top edge X label
        tx = min(max(2, x + 3), max(2, width - font_size * 3))
        tb = draw.textbbox((tx, 3), label, font_size=font_size)
        draw.rectangle([tb[0] - 2, tb[1] - 1, tb[2] + 2, tb[3] + 1], fill=(255, 255, 255, 195))
        draw.text((tx, 3), label, fill=(10, 10, 10, 240), font_size=font_size)
        # Bottom edge X label
        if show_bottom:
            by = max(2, height - (tb[3] - tb[1]) - 4)
            bb = draw.textbbox((tx, by), label, font_size=font_size)
            draw.rectangle([bb[0] - 2, bb[1] - 1, bb[2] + 2, bb[3] + 1], fill=(255, 255, 255, 195))
            draw.text((tx, by), label, fill=(10, 10, 10, 240), font_size=font_size)
        # Left edge Y label
        ty = min(max(2, y + 3), max(2, height - font_size - 4))
        lb = draw.textbbox((4, ty), label, font_size=font_size)
        draw.rectangle([lb[0] - 2, lb[1] - 1, lb[2] + 2, lb[3] + 1], fill=(255, 255, 255, 195))
        draw.text((4, ty), label, fill=(10, 10, 10, 240), font_size=font_size)
        # Right edge Y label
        if show_right:
            rx = max(2, width - (lb[2] - lb[0]) - 5)
            rb = draw.textbbox((rx, ty), label, font_size=font_size)
            draw.rectangle([rb[0] - 2, rb[1] - 1, rb[2] + 2, rb[3] + 1], fill=(255, 255, 255, 195))
            draw.text((rx, ty), label, fill=(10, 10, 10, 240), font_size=font_size)
    return Image.alpha_composite(base, overlay).convert("RGB")


def check_isolate_native(isolate, grid=0, long_edge=0, scale=1.0, contrast=1.0, sharpen=1.0):
    # Blind verification needs the exact cropped pixels; tags or resampling would change
    # what the second reader sees while the manifest still reports the source box.
    if isolate and (grid or long_edge or scale != 1.0 or contrast != 1.0 or sharpen != 1.0):
        raise ValueError("--isolate keeps native crop pixels; omit --grid, --long-edge, --scale, --contrast and --sharpen")


def isolate_crop(cropped, pad=28):
    # Place the native-resolution crop on a neutral border with a frame drawn strictly outside
    # the cropped pixels so blind verification sees exact interior pixels and no neighboring text.
    fw = ISOLATE_FRAME_WIDTH
    if pad < fw or pad > 512:
        raise ValueError(f"--pad must be between {fw} and 512 pixels")
    cropped = cropped.convert("RGB")
    w, h = cropped.size
    canvas = Image.new("RGB", (w + 2 * pad, h + 2 * pad), ISOLATE_BG)
    canvas.paste(cropped, (pad, pad))
    draw = ImageDraw.Draw(canvas)
    draw.rectangle(
        [pad - fw, pad - fw, pad + w + fw - 1, pad + h + fw - 1],
        outline=ISOLATE_FRAME_COLOR,
        width=fw,
    )
    return canvas


def draw_boxes_overlay(image, draw_boxes, base_size):
    out = image.convert("RGB")
    draw = ImageDraw.Draw(out)
    base_w, base_h = base_size
    sx = out.width / base_w
    sy = out.height / base_h
    fw = max(2, round(max(out.width, out.height) / 600))
    font_size = max(12, min(24, round(min(out.width, out.height) / 48)))
    for idx, (frac_box, label) in enumerate(draw_boxes):
        color = BOX_COLORS[idx % len(BOX_COLORS)]
        bx0, by0, bx1, by1 = crop_box(frac_box, base_w, base_h)
        x0 = int(bx0 * sx)
        y0 = int(by0 * sy)
        x1 = max(x0 + 1, int(bx1 * sx))
        y1 = max(y0 + 1, int(by1 * sy))
        # Draw strictly outside the interior pixels [x0, y0, x1-1, y1-1], clamping only at image edges.
        ox0 = max(0, x0 - fw)
        oy0 = max(0, y0 - fw)
        ox1 = min(out.width - 1, (x1 - 1) + fw)
        oy1 = min(out.height - 1, (y1 - 1) + fw)
        draw.rectangle([ox0, oy0, ox1, oy1], outline=color, width=fw)
        if label:
            tb = draw.textbbox((0, 0), label, font_size=font_size)
            tw, th = tb[2] - tb[0], tb[3] - tb[1]
            lx = min(max(2, ox0), max(2, out.width - tw - 8))
            ly = oy0 - th - 6 if oy0 >= th + 8 else min(out.height - th - 6, oy0 + fw + 2)
            ly = max(2, ly)
            draw.rectangle([lx - 2, ly - 2, lx + tw + 4, ly + th + 2], fill=color)
            draw.text((lx + 1, ly), label, fill=(255, 255, 255), font_size=font_size)
    return out


def render(image, variant, max_long_edge=0):
    if variant.rotate:
        image = _rotate_clockwise(image, variant.rotate)
    base_size = image.size
    left, top, right, bottom = variant.box
    if (left, top, right, bottom) != (0.0, 0.0, 1.0, 1.0):
        image = image.crop(crop_box(variant.box, image.width, image.height))
    if variant.long_edge and max(image.size) > variant.long_edge:
        factor = variant.long_edge / max(image.size)
        image = image.resize((max(1, round(image.width * factor)), max(1, round(image.height * factor))), Image.LANCZOS)
    if variant.scale != 1.0:
        image = image.resize((max(1, round(image.width * variant.scale)), max(1, round(image.height * variant.scale))), Image.LANCZOS)
    if variant.contrast != 1.0:
        image = ImageEnhance.Contrast(image).enhance(variant.contrast)
    if variant.sharpen != 1.0:
        image = ImageEnhance.Sharpness(image).enhance(variant.sharpen)
    if max_long_edge and max(image.size) > max_long_edge:
        factor = max_long_edge / max(image.size)
        image = image.resize((max(1, round(image.width * factor)), max(1, round(image.height * factor))), Image.LANCZOS)
    image = image.convert("RGB")
    if variant.grid:
        image = draw_grid(image, variant.grid)
    if variant.draw_boxes:
        image = draw_boxes_overlay(image, variant.draw_boxes, base_size)
    if variant.isolate:
        image = isolate_crop(image, pad=variant.pad)
    return image


def save(image, path, quality=90):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.suffix.lower() == ".png":
        with path.open("xb") as handle:
            image.save(handle, "PNG")
    else:
        with path.open("xb") as handle:
            image.save(handle, "JPEG", quality=int(quality), optimize=True)
    return {"path": str(path), "width": image.width, "height": image.height, "bytes": path.stat().st_size, "kilobytes": round(path.stat().st_size / 1024, 1)}


def target_suffix(src, format, isolate=False):
    if format not in ("auto", "png", "jpeg"):
        raise ValueError("--format must be auto, png or jpeg")
    if format == "png":
        return ".png"
    if format == "jpeg":
        return ".jpg"
    if isolate:
        # Isolated verification crops stay lossless by default so thin red frames and fine edges
        # suffer no JPEG ringing and interior pixels match the oriented source exactly.
        return ".png"
    # Lossless output for images that arrived lossless (screenshots, plots, pixel art), JPEG for
    # photographs and camera raw, where a PNG would only be bigger.
    return ".png" if Path(src).suffix.lower() in (".png", ".webp", ".gif", ".bmp", ".ppm") else ".jpg"


def prepare(src, out_dir, variants, max_long_edge=0, quality=None, prefix="", manifest=None, format="auto"):
    src = Path(src)
    out_dir = Path(out_dir)
    if not out_dir.is_dir() and out_dir.suffix.lower() in PILLOW_SUFFIXES + RAW_SUFFIXES:
        raise ValueError(f"--out takes a directory path, not an image file: {out_dir}")
    if max_long_edge < 0:
        raise ValueError("--max-long-edge must be nonnegative")
    if max_long_edge and any(v.isolate for v in variants):
        raise ValueError("--max-long-edge would resize an isolated crop; omit it or run without --isolate/--preset verify")
    for variant in variants:
        check_isolate_native(variant.isolate, variant.grid, variant.long_edge, variant.scale, variant.contrast, variant.sharpen)
    for text in [prefix] + [v.name for v in variants]:
        if "/" in text or "\\" in text:
            raise ValueError("prefix and variant name must not contain path separators")
    suffixes = [target_suffix(src, format, isolate=v.isolate) for v in variants]
    targets = [out_dir / f"{prefix}{src.stem}_{v.name}{suffix}" for v, suffix in zip(variants, suffixes)]
    if len(set(targets)) != len(targets) or any(p.exists() or p.resolve() == src.resolve() for p in targets):
        raise ValueError("prep would overwrite a source or output; choose a new --out or --prefix")
    results = []
    with display_image(src) as image:
        for variant, target, suffix in zip(variants, targets, suffixes):
            base_size = (image.height, image.width) if variant.rotate in (90, 270) else image.size
            with render(image, variant, max_long_edge=max_long_edge) as rendered:
                saved = save(rendered, target, quality=quality if quality is not None else variant.quality)
            entry = {
                **saved,
                "variant": variant.name,
                "box": list(variant.box),
                "source": str(src.resolve()),
                "source_size": list(base_size),
                "box_pixels": list(crop_box(variant.box, *base_size)),
                "transform": asdict(variant),
                "max_long_edge": max_long_edge,
                "format": suffix.lstrip("."),
            }
            if variant.isolate:
                entry["pad"] = variant.pad
            if variant.draw_boxes:
                entry["draw_boxes"] = [{"box": list(b), "box_pixels": list(crop_box(b, *base_size)), "label": lbl} for b, lbl in variant.draw_boxes]
            results.append(entry)
    if manifest:
        ledger.write_json(Path(manifest), {"variants": results})
    return results


def parse_box(text):
    if isinstance(text, (list, tuple)):
        box = tuple(float(x) for x in text)
    else:
        parts = [float(x) for x in text.replace(":", ",").split(",")]
        box = tuple(parts)
    if len(box) != 4 or not all(0.0 <= v <= 1.0 for v in box):
        raise ValueError("--box needs four comma-separated fractions between 0 and 1: left,top,right,bottom")
    left, top, right, bottom = box
    if right <= left or bottom <= top:
        raise ValueError(f"--box {text} is empty: right must exceed left and bottom must exceed top")
    return box


def parse_draw_box(text):
    if isinstance(text, (list, tuple)) and len(text) == 2 and isinstance(text[0], (list, tuple)):
        return parse_box(text[0]), str(text[1])
    raw = str(text).strip()
    if "," in raw:
        coords, _, label = raw.partition(":")
        return parse_box(coords), label.strip()
    return parse_box(raw), ""


def custom_variants(
    box=None,
    long_edge=0,
    scale=1.0,
    contrast=1.0,
    sharpen=1.0,
    quality=90,
    name=None,
    rotate=0,
    grid=0,
    isolate=False,
    pad=28,
    draw_boxes=None,
):
    parsed_draw = tuple(parse_draw_box(item) for item in (draw_boxes or ()))
    if isolate and not box:
        raise ValueError("--isolate requires --box left,top,right,bottom")
    if parsed_draw and box:
        raise ValueError("--draw-box draws on the full view; omit --box or use --preset verify for paired views")
    if isolate and (pad < ISOLATE_FRAME_WIDTH or pad > 512):
        raise ValueError(f"--pad must be between {ISOLATE_FRAME_WIDTH} and 512 pixels")
    check_isolate_native(isolate, grid, long_edge, scale, contrast, sharpen)
    if isolate:
        default_name = "isolated"
    elif box:
        default_name = "crop"
    elif parsed_draw:
        default_name = "overlay"
    elif grid:
        default_name = "grid"
    else:
        default_name = "full"
    spec = Variant(
        name or default_name,
        box=parse_box(box) if box else (0.0, 0.0, 1.0, 1.0),
        long_edge=long_edge,
        scale=scale,
        contrast=contrast,
        sharpen=sharpen,
        quality=quality,
        rotate=rotate,
        grid=grid,
        isolate=isolate,
        pad=pad,
        draw_boxes=parsed_draw,
    )
    return [spec]


PRESET_CHOICES = list(PRESETS) + ["verify"]


def variant_list(
    preset,
    box=None,
    long_edge=0,
    scale=1.0,
    contrast=1.0,
    sharpen=1.0,
    quality=90,
    name=None,
    rotate=0,
    grid=0,
    isolate=False,
    pad=28,
    draw_boxes=None,
):
    if long_edge < 0 or not 1 <= quality <= 100:
        raise ValueError("long edge must be nonnegative; JPEG quality must be 1 to 100")
    if not all(math.isfinite(v) and v > 0 for v in (scale, contrast, sharpen)):
        raise ValueError("scale, contrast and sharpen must be finite and positive")
    if rotate not in ROTATE_ANGLES:
        raise ValueError("--rotate must be 0, 90, 180 or 270")
    if grid < 0 or grid == 1 or grid > 20:
        raise ValueError("--grid divisions must be 0 (off) or between 2 and 20")
    if pad < ISOLATE_FRAME_WIDTH or pad > 512:
        raise ValueError(f"--pad must be between {ISOLATE_FRAME_WIDTH} and 512 pixels")
    if preset == "verify":
        if not box:
            raise ValueError("--preset verify requires --box left,top,right,bottom")
        if isolate:
            raise ValueError("--preset verify creates its own isolated view; omit --isolate")
        if draw_boxes:
            raise ValueError("--preset verify draws --box automatically; omit --draw-box")
        if scale != 1.0 or contrast != 1.0 or sharpen != 1.0:
            raise ValueError("--preset verify keeps native crop pixels; omit --scale, --contrast and --sharpen")
        parsed_box = parse_box(box)
        prefix_name = f"{name}_" if name else ""
        return [
            Variant(
                f"{prefix_name}overlay",
                long_edge=long_edge or 1568,
                quality=quality,
                rotate=rotate,
                grid=grid or 10,
                draw_boxes=((parsed_box, name or ""),),
            ),
            Variant(
                f"{prefix_name}isolated",
                box=parsed_box,
                quality=quality,
                rotate=rotate,
                isolate=True,
                pad=pad,
            ),
        ]
    if box or long_edge or scale != 1.0 or contrast != 1.0 or sharpen != 1.0 or name or rotate or grid or isolate or draw_boxes:
        return custom_variants(
            box,
            long_edge,
            scale,
            contrast,
            sharpen,
            quality,
            name,
            rotate=rotate,
            grid=grid,
            isolate=isolate,
            pad=pad,
            draw_boxes=draw_boxes,
        )
    if preset not in PRESETS:
        raise ValueError(f'unknown preset {preset!r}; choose from {", ".join(PRESET_CHOICES)}')
    return [replace(v, quality=quality) for v in PRESETS[preset]]


def probe_card(path):
    # Synthetic card for the paid reachability probe: a legible number, a colored square and a
    # distinct shape. Drawn locally so the probe needs no user image and no personal data.
    path = Path(path)
    if path.is_file() and path.stat().st_size > 0:
        return str(path)
    width, height = 640, 480
    image = Image.new("RGB", (width, height), (250, 250, 246))
    draw = ImageDraw.Draw(image)
    draw.rectangle([40, 40, 200, 200], fill=(200, 30, 30))
    draw.ellipse([430, 60, 600, 230], fill=(25, 70, 190))
    draw.text((250, 210), "42", fill=(10, 10, 10), font_size=190)
    return save(image, path, quality=92)["path"]
