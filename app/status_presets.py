"""Status presets: persistent status screens and «ПОМОДОРО» rendering.

All status/countdown text uses the single system TerminusPixel16-Bold 16 px strike.
Lines wider than 64 px are scrolled horizontally (ping-pong) at a readable speed
instead of shrinking the font; short lines stay centered as before.
"""
from __future__ import annotations

import io
import math

from PIL import Image

from . import clocks, fonts as kfonts, presets as scene_presets
from .timers import format_remaining

BLACK = (0, 0, 0)

PERSISTENT = [
    {"id": "busy", "name": "ЗАНЯТ", "text": "ЗАНЯТ", "color": "ff453a",
     "desc": "Горит, пока не отключишь в веб"},
    {"id": "call", "name": "ЗВОНОК", "text": "ЗВОНОК", "color": "ffd60a",
     "desc": "Горит, пока не отключишь в веб"},
    {"id": "free", "name": "СВОБОДЕН", "text": "СВОБОДЕН", "color": "00ff88",
     "desc": "Горит, пока не отключишь в веб"},
]
TIMED = {
    "id": "busy_timer", "name": "ПОМОДОРО", "text": "ЗАНЯТ", "color": "ff453a",
    "desc": "Таймер и статус ЗАНЯТ с анимацией",
}
POMODORO_CYCLE_S = 10.0
POMODORO_STATUS_S = 3.0
POMODORO_STATUS_AT_S = POMODORO_CYCLE_S - POMODORO_STATUS_S
POMODORO_TEXT_DEFAULT = "ЗАНЯТ"
POMODORO_TEXT_MAX = 9
PRESET_TEXT_EN = {"busy": "BUSY", "call": "MEETING", "free": "FREE", "busy_timer": "BUSY"}
PRESET_TEXT_RU = {"busy": "ЗАНЯТ", "call": "ЗВОНОК", "free": "СВОБОДЕН", "busy_timer": "ЗАНЯТ"}


def preset_text(pid: str, lang: str = "en") -> str:
    """Localized LED-panel label for a status preset (English default, Russian only on selection)."""
    tbl = PRESET_TEXT_RU if str(lang or "en").strip().lower() == "ru" else PRESET_TEXT_EN
    return tbl.get(pid, tbl["busy"])


ALL_DEFS = PERSISTENT + [TIMED]
DEF_BY_ID = {d["id"]: d for d in ALL_DEFS}

ANIMATIONS = [
    {"id": "static", "name": "Статично"},
    {"id": "blink", "name": "Мигание"},
    {"id": "pulse", "name": "Пульс"},
    {"id": "slide", "name": "Сдвиг"},
]
ANIM_IDS = [a["id"] for a in ANIMATIONS]

PRESET_ANIMS = {
    "busy": ["static", "blink", "pulse", "slide"],
    "call": ["static", "blink", "pulse", "slide"],
    "free": ["static", "blink", "pulse", "slide"],
    "busy_timer": ["static", "blink", "pulse", "slide"],
}
FINISH_OPTIONS = [
    {"id": "free", "name": "Включить «СВОБОДЕН»"},
    {"id": "prev", "name": "Вернуть прежний режим"},
    {"id": "off", "name": "Выключить экран"},
]
FINISH_IDS = [f["id"] for f in FINISH_OPTIONS]

DEFAULT_CONFIG = {
    "busy": {"animation": "pulse", "speed": 25, "font": kfonts.DEFAULT_FONT},
    "call": {"animation": "blink", "speed": 25, "font": kfonts.DEFAULT_FONT},
    "free": {"animation": "pulse", "speed": 25, "font": kfonts.DEFAULT_FONT},
    "busy_timer": {
        "animation": "pulse",
        "speed": 25,
        "font": kfonts.DEFAULT_FONT,
        "duration_min": 25,
        "on_finish": "free",
        "text": "ЗАНЯТ",
    },
}


def max_text_chars(w: int = 64) -> int:
    """Maximum characters allowed for custom Pomodoro status text."""
    return max(1, min(POMODORO_TEXT_MAX, int(w) // 7))


def text_width(text: str, w: int = 64, font: str = kfonts.DEFAULT_FONT) -> int:
    """Exact strip width in the single fixed 16 px system font (never shrunk)."""
    t = str(text or "").strip()
    if not t:
        return 0
    return kfonts.render_strip_mask(t, size=kfonts.FIXED_FONT_SIZE, font_key=kfonts.normalize_font(font),
                                    panel_h=16).width


def text_fits(text: str, w: int = 64, font: str = kfonts.DEFAULT_FONT) -> bool:
    """Validate custom preset text by allowed length; wider lines scroll, not shrink."""
    t = str(text or "").strip()
    if not t or len(t) > max_text_chars(w):
        return False
    return True


def _rgb(color) -> tuple[int, int, int]:
    if isinstance(color, tuple):
        return color
    s = str(color or "ff453a").strip().lstrip("#")
    if len(s) != 6:
        s = "ff453a"
    try:
        return int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)
    except ValueError:
        return 255, 69, 58


def _palette(col: tuple[int, int, int]) -> bytes:
    """Fixed 8-colour palette for status/timed-busy frames (all frames use the same colours)."""
    cols = [
        BLACK,
        col,
        tuple(int(v * 0.76) for v in col),
        tuple(int(v * 0.50) for v in col),
        tuple(int(v * 0.35) for v in col),
        tuple(int(v * 0.25) for v in col),
        tuple(int(v * 0.14) for v in col),
        (255, 255, 255),
    ]
    raw = bytearray()
    for r, g, b in cols:
        raw.extend((r, g, b))
    while len(raw) < 16 * 3:
        raw.extend((0, 0, 0))
    return bytes(raw)


def animation_cycle_s(speed: int) -> float:
    """Cycle duration for preset animations — exactly the same 0..100 scale as text/scenes."""
    if speed <= 0:
        return 0.0
    return scene_presets.anim_cycle_s(speed)


def render_status_frame(
    text: str,
    color="ff453a",
    animation: str = "static",
    speed: int = 40,
    elapsed: float = 0.0,
    w: int = 64,
    h: int = 16,
    font: str = kfonts.DEFAULT_FONT,
    scroll_offset: int | None = None,
) -> Image.Image:
    """Single-line status rendered with the unified fixed-size 1-bit font engine."""
    col = _rgb(color)
    img = Image.new("RGB", (w, h), BLACK)
    fkey = kfonts.normalize_font(font)
    norm_text = str(text or "").strip() or POMODORO_TEXT_DEFAULT
    mask = kfonts.render_strip_mask(norm_text, size=kfonts.FIXED_FONT_SIZE,
                                    font_key=fkey, panel_h=h)
    tw = mask.width
    cycle = animation_cycle_s(speed)
    phase = 0.0 if not cycle else (elapsed / cycle) % 1.0
    anim = animation if speed > 0 else "static"
    off = 0
    fill = col
    if anim == "blink":
        fill = col if phase < 0.55 else tuple(int(v * 0.25) for v in col)
    elif anim == "pulse":
        k = 0.38 + 0.62 * (0.5 + 0.5 * math.cos(2 * math.pi * phase))
        if k >= 0.86:
            fill = col
        elif k >= 0.66:
            fill = tuple(int(v * 0.76) for v in col)
        elif k >= 0.50:
            fill = tuple(int(v * 0.50) for v in col)
        else:
            fill = tuple(int(v * 0.35) for v in col)

    if tw <= w:
        if anim == "slide":
            amp = max(2, min(7, max(0, (w - tw) // 2)))
            off = int(round(amp * math.sin(2 * math.pi * phase)))
        x = (w - tw) // 2 + off
    else:
        # Wider than the panel: never shrink/substitute the font — scroll the full line.
        span = tw - w
        if scroll_offset is not None:
            soff = max(0, min(span, int(scroll_offset)))
        else:
            soff = kfonts.pingpong_offset(span, elapsed)
        x = -soff
    kfonts.paste_strip(img, mask, x, fill, clip_x0=0, clip_x1=w)
    return img


def _is_scrolling_text(text: str, w: int, font: str) -> bool:
    return text_width(text, w, font) > w


def build_status_gif(
    text: str,
    color="ff453a",
    animation: str = "static",
    speed: int = 40,
    fps: int = 20,
    font: str = kfonts.DEFAULT_FONT,
) -> bytes:
    """Loopable GIF for a persistent status preset with a 1 px-crisp fixed 16 px font."""
    col = _rgb(color)
    norm_text = str(text or "").strip() or POMODORO_TEXT_DEFAULT
    scrolling = _is_scrolling_text(norm_text, 64, font)
    if scrolling:
        span = text_width(norm_text, 64, font) - 64
        scroll_cycle = max(0.4, 2.0 * span / kfonts.SCROLL_SPEED)
    else:
        scroll_cycle = 0.0

    if speed <= 0 or animation == "static":
        if scrolling:
            cycle = scroll_cycle
            n = max(2, min(120, int(round(cycle * fps))))
            interval_ms = max(20, int(round(cycle * 1000.0 / n / 10.0)) * 10)
            delay_cs = max(2, int(round(interval_ms / 10.0)))
            frames = [
                render_status_frame(norm_text, color, "static", 0, cycle * i / float(n), font=font)
                for i in range(n)
            ]
            return _encode_block(frames, delay_cs, col)
        frames = [render_status_frame(norm_text, color, "static", 0, 0.0, font=font)]
        delay_cs = 2
    else:
        cycle = max(animation_cycle_s(speed), scroll_cycle)
        n = max(2, min(120, int(round(cycle * fps))))
        interval_ms = max(20, int(round(cycle * 1000.0 / n / 10.0)) * 10)
        delay_cs = max(2, int(round(interval_ms / 10.0)))
        frames = [
            render_status_frame(norm_text, color, animation, speed, cycle * i / float(n), font=font)
            for i in range(n)
        ]
    return _encode_block(frames, delay_cs, col)


def render_timer_page(remaining: int, color="ff453a", w: int = 64, h: int = 16,
                      scroll_t: float = 0.0) -> Image.Image:
    """Single-line countdown in crisp 1-bit tabular TerminusPixel16-Bold at fixed 16 px."""
    col = _rgb(color)
    img = Image.new("RGB", (w, h), BLACK)
    text = format_remaining(max(0, int(remaining)))
    long_fmt = len(text) > 5
    strike = clocks.FIXED_STRIKE
    colon_pad = 2 if long_fmt else 3
    clocks._draw_tabular_scrolled(img, text, strike, (h - 10) // 2, col, colon_pad=colon_pad, scroll_t=scroll_t)
    return img


def render_pomodoro_status(
    color="ff453a",
    animation: str = "pulse",
    speed: int = 25,
    elapsed_in_status: float = 0.0,
    w: int = 64,
    h: int = 16,
    text: str = POMODORO_TEXT_DEFAULT,
    font: str = kfonts.DEFAULT_FONT,
) -> Image.Image:
    """Full-screen custom status text with the same effects and font as the other presets."""
    return render_status_frame(
        text or POMODORO_TEXT_DEFAULT, color, animation, speed, elapsed_in_status, w, h, font=font
    )


def _encode_block(frames: list[Image.Image], delay_cs: int, col: tuple[int, int, int]) -> bytes:
    return scene_presets._encode_gif_raw(frames, delay_cs, _palette(col), use_delta=False)


def build_timed_block(
    start_remaining: int,
    total: int,
    color="ff453a",
    animation: str = "pulse",
    speed: int = 25,
    elapsed: float = 0.0,
    fps: int = 20,
    seconds: int = 1,
    text: str = POMODORO_TEXT_DEFAULT,
    font: str = kfonts.DEFAULT_FONT,
) -> tuple[bytes, int, int]:
    """One 1-second panel block (7 s timer page + 3 s animated status page)."""
    col = _rgb(color)
    n = max(1, int(round(fps * seconds)))
    phase = elapsed % POMODORO_CYCLE_S
    if phase >= POMODORO_STATUS_AT_S:
        st_elapsed = phase - POMODORO_STATUS_AT_S
        frames = [
            render_pomodoro_status(
                color, animation, speed, st_elapsed + k / float(fps), w=64, h=16, text=text, font=font
            )
            for k in range(n)
        ]
    else:
        frames = [render_timer_page(start_remaining, color, scroll_t=k / float(fps)) for k in range(n)]
    interval_ms = int(round(1000.0 / fps))
    delay_cs = max(2, int(round(interval_ms / 10.0)))
    data = _encode_block(frames, delay_cs, col)
    return data, n, delay_cs * 10


def build_timed_preview(
    color="ff453a",
    animation: str = "pulse",
    speed: int = 25,
    remaining: int = 1500,
    total: int = 1500,
    seconds: int = 4,
    fps: int = 20,
    text: str = POMODORO_TEXT_DEFAULT,
    font: str = kfonts.DEFAULT_FONT,
) -> bytes:
    """Card preview: 3 s timer page + 1 s animated status page (loops)."""
    col = _rgb(color)
    total_n = max(1, int(round(fps * 4.0)))
    split = int(round(fps * 3.0))
    timer_frames = [render_timer_page(remaining, color, scroll_t=k / float(fps)) for k in range(split)]
    frames = list(timer_frames)
    for k in range(total_n - split):
        frames.append(
            render_pomodoro_status(color, animation, speed, k / float(fps), text=text, font=font)
        )
    interval_ms = int(round(1000.0 / fps))
    delay_cs = max(2, int(round(interval_ms / 10.0)))
    return _encode_block(frames, delay_cs, col)


def fired_png(color="ff453a", blink_on: bool = True, w: int = 64, h: int = 16) -> bytes:
    img = render_timer_page(0, color, w, h) if blink_on else Image.new("RGB", (w, h), BLACK)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def static_frame_png(
    remaining: int,
    total: int,
    color="ff453a",
    animation: str = "static",
    speed: int = 0,
    w: int = 64,
    h: int = 16,
) -> bytes:
    img = render_timer_page(remaining, color, w, h)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()
