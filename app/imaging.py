"""Image / GIF / pixel-grid transformations for the 64x16 panel."""
from __future__ import annotations

import io
import re

from PIL import Image, ImageDraw, ImageFont, ImageOps

from . import fonts as kfonts


def _rgb(value: str) -> tuple[int, int, int]:
    s = (value or "").strip().lstrip("#")
    if not re.fullmatch(r"[0-9a-fA-F]{6}", s):
        raise ValueError(f"bad colour {value!r}")
    return int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)


def resize_image(data: bytes, w: int, h: int, fit: str = "stretch") -> bytes:
    """PNG/JPG -> panel-sized PNG. fit: stretch | contain | cover."""
    img = Image.open(io.BytesIO(data))
    img.load()
    img = img.convert("RGB")
    if fit == "cover":
        out = ImageOps.fit(img, (w, h), Image.LANCZOS)
    elif fit == "contain":
        out = Image.new("RGB", (w, h), (0, 0, 0))
        copy = img.copy()
        copy.thumbnail((w, h), Image.LANCZOS)
        out.paste(copy, ((w - copy.width) // 2, (h - copy.height) // 2))
    else:
        out = img.resize((w, h), Image.LANCZOS)
    buf = io.BytesIO()
    out.save(buf, "PNG")
    return buf.getvalue()


from . import presets


def gif_frames(data: bytes, w: int, h: int, max_frames: int = 160) -> tuple[list[Image.Image], list[int]]:
    """Any GIF -> list of panel-sized RGB frames and their durations (ms)."""
    gif = Image.open(io.BytesIO(data))
    n = getattr(gif, "n_frames", 1)
    frames, durations = [], []
    for i in range(min(n, max_frames)):
        gif.seek(i)
        fr = gif.convert("RGB")
        if fr.size != (w, h):
            fr = ImageOps.fit(fr, (w, h), Image.LANCZOS)
        frames.append(fr)
        durations.append(max(20, int(gif.info.get("duration", 100) or 100)))
    if not frames:
        raise ValueError("empty gif")
    return frames, durations


def _resample_gif_timeline(frames: list[Image.Image], durations: list[int], speed: int) -> list[Image.Image]:
    """Resample variable-delay GIF frames onto the panel's fixed 20 ms (50 fps) clock."""
    s = max(0, min(100, int(speed)))
    if s == 0 or len(frames) <= 1:
        return [frames[0]]
    # Calibrate so speed 25 (default) == 1.0x real-time; speed 1 -> ~0.40x; speed 100 -> ~2.9x
    if s <= 25:
        rate = 0.40 * ((1.0 / 0.40) ** ((s - 1) / 24.0))
    else:
        rate = 1.0 * ((2.9 / 1.0) ** ((s - 25) / 75.0))
    total_ms = sum(durations)
    target_ms = total_ms / rate
    target_n = max(6, min(240, int(round(target_ms / float(presets.HW_FRAME_MS)))))
    cum = []
    acc = 0
    for d in durations:
        acc += d
        cum.append(acc)
    out = []
    for i in range(target_n):
        pos = (i + 0.5) / target_n * total_ms
        idx = 0
        while idx < len(cum) - 1 and pos >= cum[idx]:
            idx += 1
        out.append(frames[idx])
    return out


def _fitted_gif_timeline(data: bytes, w: int, h: int, speed: int) -> tuple[bytes, list[Image.Image]]:
    """Canonical fixed palette + speed-resampled frames trimmed to fit the panel GIF slot.

    Returns (palette, frames); palette comes from the original GIF frames, never from the
    speed-resampled subset, so changing speed never shifts colours.
    """
    frames, durations = gif_frames(data, w, h)
    palette = presets.make_palette(frames, 16)
    sampled = _resample_gif_timeline(frames, durations, speed)
    if len(sampled) <= 1:
        return palette, sampled
    raw = presets._gif(sampled, presets.HW_FRAME_MS, palette=palette)
    while len(raw) > presets.MAX_PANEL_GIF_BYTES and len(sampled) > 6:
        # Deterministic frame reduction for very long external GIFs; both preview and panel use it
        sampled = [sampled[int(i * len(sampled) / max(6, int(len(sampled) * 0.92))) % len(sampled)]
                   for i in range(max(6, int(len(sampled) * 0.92)))]
        raw = presets._gif(sampled, presets.HW_FRAME_MS, palette=palette)
    return palette, sampled


def prepare_gif_for_panel(data: bytes, w: int, h: int, speed: int = 25) -> tuple[bytes, str, int]:
    """Return (bytes, 'png'|'gif', n_frames) sampled for the panel's 50 fps GIF player."""
    palette, sampled = _fitted_gif_timeline(data, w, h, speed)
    if len(sampled) <= 1:
        img = presets.quantize_rgb(sampled[0], palette)
        buf = io.BytesIO()
        img.save(buf, "PNG")
        return buf.getvalue(), "png", 1
    return presets._gif(sampled, presets.HW_FRAME_MS, palette=palette), "gif", len(sampled)


def gif_sprite_png(data: bytes, w: int, h: int, speed: int = 25) -> tuple[bytes, int, int]:
    """All resampled GIF frames in one horizontal sprite; returns (png, n_frames, interval_ms)."""
    palette, sampled = _fitted_gif_timeline(data, w, h, speed)
    # Quantize through the same fixed palette as the panel GIF -> preview colours == panel colours
    qframes = [presets.quantize_rgb(fr, palette) for fr in sampled]
    sprite = Image.new("RGB", (w * len(qframes), h), (0, 0, 0))
    for i, fr in enumerate(qframes):
        sprite.paste(fr, (i * w, 0))
    buf = io.BytesIO()
    sprite.save(buf, "PNG")
    return buf.getvalue(), len(qframes), (0 if len(qframes) <= 1 else presets.HW_FRAME_MS)


def pixels_to_png(pixels: dict[str, str], w: int, h: int) -> bytes:
    """{"x,y": "#rrggbb"} -> panel-sized PNG on black."""
    img = Image.new("RGB", (w, h), (0, 0, 0))
    px = img.load()
    for key, color in (pixels or {}).items():
        m = re.fullmatch(r"\s*(\d+)\s*,\s*(\d+)\s*", str(key))
        if not m:
            continue
        x, y = int(m.group(1)), int(m.group(2))
        if 0 <= x < w and 0 <= y < h:
            try:
                px[x, y] = _rgb(str(color))
            except ValueError:
                continue
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def first_frame_png(data: bytes, w: int, h: int) -> bytes:
    img = Image.open(io.BytesIO(data))
    img.seek(0)
    fr = img.convert("RGB")
    if fr.size != (w, h):
        fr = fr.resize((w, h), Image.LANCZOS)
    buf = io.BytesIO()
    fr.save(buf, "PNG")
    return buf.getvalue()


def text_preview_png(text: str, color: str, w: int, h: int) -> bytes:
    """Tiny 64x16 preview of a text item for the media library (canonical pixel face)."""
    img = Image.new("RGB", (w, h), (0, 0, 0))
    try:
        fill = _rgb(color)
    except ValueError:
        fill = (255, 255, 255)
    # Never truncate or shrink: fixed 16 px TerminusPixel16-Bold; long lines show the
    # first marquee frame left-aligned (the live Text screen scrolls them in frames).
    mask = kfonts.render_strip_mask(text or "", size=kfonts.FIXED_FONT_SIZE,
                                    font_key=kfonts.DEFAULT_FONT, panel_h=h)
    if mask.width <= max(1, w - 2):
        x = max(1, (w - mask.width) // 2)
    else:
        x = 1
    kfonts.paste_strip(img, mask, x, fill, clip_x0=1, clip_x1=w)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()
