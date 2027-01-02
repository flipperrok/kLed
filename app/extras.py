"""Extra kLed modes: events/countdowns, reminders, finance, alarms/sunrise and playlist storage."""
from __future__ import annotations

import asyncio
import io
import json
import math
import os
import random
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, date
from pathlib import Path
from typing import Optional

from PIL import Image, ImageDraw, ImageFont

from . import clocks, fonts as kfonts, presets as scene_presets

BASE_DIR = Path(__file__).resolve().parent.parent
FONT_DIR = BASE_DIR / "fonts"
DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
W, H = 64, 16

BLACK = (0, 0, 0)
WHITE = (255, 255, 255)
AMBER = (255, 176, 32)
AMBER_L = (255, 214, 130)
GREEN = (0, 255, 136)
RED = (255, 80, 80)
CYAN = (76, 201, 255)
BLUE = (120, 160, 255)
GOLD = (255, 200, 60)
PINK = (255, 120, 180)
GREY = (150, 158, 172)
NAVY = (10, 14, 36)
PURPLE = (140, 80, 220)
ORANGE = (255, 130, 40)
YELLOW = (255, 220, 110)

FONT_OPTIONS = kfonts.FONT_OPTIONS
EVENT_TITLE_SIZE = {"pixel": kfonts.FIXED_FONT_SIZE}
# Event screen geometry (64x16):
#   icon cell 14x14 at x=0..13, y=1..14 (all icons have >= 1 px transparent border);
#   col 14 is the icon/text breathing gap;
#   text box x=15..62 (48 px); col 63 is the matching 1 px right outer margin.
# Texts start with at least one blank column after the icon cell and end with at least
# one blank column before the right edge. The days term keeps the canonical 16 px face
# and full scroll for wider strings. EVENT_TEXT_Y=1 optically centres the glyph ink
# (font masks centre ink on row 7) against the event icon (ink centre ~row 8).
EVENT_ICON_X = 0
EVENT_ICON_Y = 1
EVENT_TERM_X0 = 15
EVENT_TERM_W = 48
EVENT_TEXT_Y = 1
# Live HH:MM:SS countdown: canonical TerminusPixel16-Bold at 14 px with 1 px tracking.
# At 16 px the 8 glyphs need 53 px (46 px ink + 7 px gaps) and do not fit the 48 px box
# beside the icon; at 14 px they are at most 45 px wide (6*6 + 2*1 + 7), so every digit
# and colon stays visually separated.
EVENT_COUNTDOWN_SIZE = 14
EVENT_COUNTDOWN_GAP = 1


def font_for(key: str, size: Optional[int] = None) -> ImageFont.FreeTypeFont:
    """Return the single canonical TerminusPixel16-Bold 16 px font (legacy args ignored)."""
    path = kfonts.resolve_font(kfonts.normalize_font(key))
    return kfonts.truetype_cached(path or str(FONT_DIR / "TerminusPixel16-Bold.ttf"), kfonts.FIXED_FONT_SIZE)


def event_text_style(cfg: dict) -> tuple[str, int]:
    """Single font key + logical size shared by every Events text surface."""
    key = kfonts.normalize_font(cfg.get("font"))
    return key, kfonts.FIXED_FONT_SIZE


def event_title_mask(cfg: dict, title: str) -> Image.Image:
    key, size = event_text_style(cfg)
    return kfonts.render_strip_mask(title, size=size, font_key=key, panel_h=H)


def event_text_mask(cfg: dict, text: str, gap: int = 1) -> Image.Image:
    """Render event term/countdown with the exact same fixed 16 px font and strike as the title.

    Never switches to another font or a smaller strike for long strings; if the text is
    wider than the 48 px box beside the icon the caller scrolls it instead.
    """
    key, size = event_text_style(cfg)
    return kfonts.render_strip_mask(text, size=size, font_key=key, panel_h=H, gap=gap)


def _rgb(h: str, fallback=(255, 176, 32)) -> tuple[int, int, int]:
    h = (h or "").strip().lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    try:
        return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))
    except Exception:  # noqa: BLE001
        return fallback


def _mix(a, b, k):
    k = max(0.0, min(1.0, k))
    return tuple(int(a[i] + (b[i] - a[i]) * k) for i in range(3))


def _encode_gif(
    frames: list[Image.Image],
    interval_ms: int,
    n_colors: int = 16,
    delays_ms: list[int] | None = None,
) -> bytes:
    if delays_ms is None:
        left = max(20, int(round(interval_ms)))
        if left > EVENT_MAX_GIF_DELAY_MS:
            exp_f: list[Image.Image] = []
            exp_d: list[int] = []
            for fr in frames:
                rem = left
                while rem > 0:
                    step = min(EVENT_MAX_GIF_DELAY_MS, rem)
                    exp_f.append(fr)
                    exp_d.append(max(2, min(3000, int(round(step / 10.0)))))
                    rem -= step
            pal = scene_presets.make_palette(exp_f, n_colors)
            return scene_presets._encode_gif_raw(exp_f, exp_d, pal, use_delta=False)
        pal = scene_presets.make_palette(frames, n_colors)
        delay_cs = max(2, min(3000, int(round(interval_ms / 10.0))))
        return scene_presets._encode_gif_raw(frames, delay_cs, pal, use_delta=False)
    if len(delays_ms) != len(frames):
        raise ValueError("delays_ms must match frames length")
    exp_frames: list[Image.Image] = []
    delays_cs: list[int] = []
    for fr, ms in zip(frames, delays_ms):
        rem = max(20, int(round(ms)))
        while rem > 0:
            step = min(EVENT_MAX_GIF_DELAY_MS, rem)
            exp_frames.append(fr)
            delays_cs.append(max(2, min(3000, int(round(step / 10.0)))))
            rem -= step
    pal = scene_presets.make_palette(exp_frames, n_colors)
    return scene_presets._encode_gif_raw(exp_frames, delays_cs, pal, use_delta=False)


def _encode_png(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def _sprite_png(frames: list[Image.Image]) -> bytes:
    sp = Image.new("RGB", (W * len(frames), H), BLACK)
    for i, fr in enumerate(frames):
        sp.paste(fr.convert("RGB"), (i * W, 0))
    return _encode_png(sp)


def _state_load(path: Path, default: dict) -> dict:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            out = dict(default)
            out.update(raw)
            return out
    except Exception:  # noqa: BLE001
        pass
    return dict(default)


def _state_save(path: Path, st: dict) -> None:
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


# =========================================================================== icons

def _icon_14(kind: str, accent: Optional[tuple[int, int, int]] = None) -> Image.Image:
    s = 14
    im = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    acc = accent or RED
    acc_hi = _mix(acc, WHITE, 0.40)
    if kind == "gift":
        d.rectangle((1, 6, 12, 12), fill=acc + (255,))
        d.rectangle((1, 6, 12, 6), fill=acc_hi + (255,))
        d.rectangle((6, 5, 7, 12), fill=GOLD + (255,))
        d.rectangle((5, 5, 8, 5), fill=GOLD + (255,))
        d.rectangle((2, 2, 4, 4), fill=GOLD + (255,))
        d.rectangle((9, 2, 11, 4), fill=GOLD + (255,))
        d.point([(5, 4), (6, 4), (7, 4), (8, 4)], fill=GOLD + (255,))
    elif kind == "cake":
        d.rectangle((1, 8, 12, 12), fill=acc + (255,))
        d.rectangle((2, 4, 11, 8), fill=acc_hi + (255,))
        d.rectangle((4, 4, 5, 8), fill=(255, 110, 140, 255))
        d.rectangle((8, 4, 9, 8), fill=(255, 110, 140, 255))
        d.rectangle((6, 1, 7, 3), fill=CYAN + (255,))
        d.point([(6, 0), (7, 0)], fill=YELLOW + (255,))
        d.rectangle((1, 12, 12, 12), fill=(200, 90, 120, 255))
    elif kind == "case":
        acc_sh = _mix(acc, BLACK, 0.35)
        acc_ri = _mix(acc, BLACK, 0.48)
        # Telescopic pull handle (y=0..2, x=5..8, hollow center)
        d.rectangle((5, 0, 8, 0), fill=(220, 226, 236, 255))
        d.line([(5, 1), (5, 2)], fill=(150, 158, 172, 255))
        d.line([(8, 1), (8, 2)], fill=(150, 158, 172, 255))
        # Upright hardshell suitcase body (x=3..10, y=3..11) with beveled corners & vertical ribs
        d.rectangle((4, 3, 9, 11), fill=acc + (255,))
        d.rectangle((3, 4, 10, 10), fill=acc + (255,))
        d.line([(4, 3), (9, 3)], fill=acc_hi + (255,))
        d.point((3, 4), fill=acc_hi + (255,))
        d.line([(10, 4), (10, 10)], fill=acc_sh + (255,))
        d.line([(4, 11), (9, 11)], fill=acc_sh + (255,))
        d.line([(5, 5), (5, 9)], fill=acc_ri + (255,))
        d.line([(8, 5), (8, 9)], fill=acc_ri + (255,))
        d.line([(6, 5), (6, 9)], fill=acc_hi + (255,))
        # Two caster wheels under corners (x=4 and x=9, y=12..13)
        for wx in (4, 9):
            d.point((wx, 12), fill=(120, 128, 142, 255))
            d.point((wx, 13), fill=(205, 212, 225, 255))
    elif kind == "tree":
        # 14x14 Christmas tree: gold star, three green tiers, ornaments, trunk
        d.polygon([(7, 1), (10, 5), (4, 5)], fill=(30, 170, 90, 255))
        d.polygon([(7, 4), (12, 9), (2, 9)], fill=(20, 140, 76, 255))
        d.polygon([(7, 7), (13, 12), (1, 12)], fill=(16, 120, 66, 255))
        d.line([(7, 2), (5, 5)], fill=(80, 220, 140, 255))
        d.line([(7, 5), (4, 9)], fill=(80, 220, 140, 255))
        d.line([(7, 8), (3, 12)], fill=(80, 220, 140, 255))
        d.rectangle((6, 12, 8, 13), fill=(150, 94, 46, 255))
        for (x, y) in ((7, 0), (6, 1), (8, 1), (7, 2)):
            d.point((x, y), fill=GOLD + (255,))
        for (x, y) in ((6, 6), (9, 8), (5, 10), (8, 10), (4, 11), (10, 11)):
            d.point((x, y), fill=acc + (255,))
    elif kind == "heart":
        rows = [
            "..##...##..",
            ".####.####.",
            "###########",
            "###########",
            ".#########.",
            "..#######..",
            "...#####...",
            "....###....",
            ".....#.....",
        ]
        for j, row in enumerate(rows):
            for i, ch in enumerate(row):
                if ch == "#":
                    d.point((1 + i, 3 + j), fill=acc + (255,))
    elif kind == "star":
        d.polygon([(7, 1), (9, 5), (13, 6), (10, 9), (11, 13), (7, 11), (3, 13), (4, 9), (1, 6), (5, 5)], fill=acc + (255,))
    else:  # balloon
        d.ellipse((3, 1, 10, 8), fill=acc + (255,))
        d.rectangle((6, 8, 7, 11), fill=GREY + (255,))
        d.point([(7, 12), (6, 13)], fill=GREY + (255,))
    return im


def _icon_12_bell(shake: bool = False) -> Image.Image:
    im = Image.new("RGBA", (12, 12), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    ox = 1 if shake else 0
    d.rectangle((4 + ox, 2, 7 + ox, 8), fill=GOLD + (255,))
    d.rectangle((3 + ox, 4, 8 + ox, 8), fill=GOLD + (255,))
    d.rectangle((2 + ox, 8, 9 + ox, 9), fill=AMBER + (255,))
    d.rectangle((5 + ox, 1, 6 + ox, 1), fill=AMBER + (255,))
    d.rectangle((5 + ox, 10, 6 + ox, 10), fill=AMBER + (255,))
    return im


# =========================================================================== events

EVENT_SCROLL_SPEED = 20.0  # px/s — comfortable reading speed for long event titles
EVENT_FRAME_MS = 100
EVENT_FIREWORK_MS = 80
EVENT_MIN_SCREEN_S = 5      # "Смена экранов, с": allowed range 5..60, default 8 s
EVENT_MAX_SCREEN_S = 60
EVENT_DEFAULT_SCREEN_S = 8
EVENT_MIN_COUNTDOWN_LEAD_MIN = 0     # 0 = continuous countdown disabled (legacy rotation)
EVENT_MAX_COUNTDOWN_LEAD_MIN = 120   # last N minutes before an event are a continuous countdown
EVENT_DEFAULT_COUNTDOWN_LEAD_MIN = 10
EVENT_CONT_SEGMENT_S = 12       # 12 s local hardware countdown GIF (<= 3.3 KB single-RPC upload, 1000 ms/frame, 0 BLE while playing)
EVENT_CONT_MAX_TAIL_S = 13      # absorb <= 13 s into final segment (<= 3,468 B <= 3,500 B single-RPC limit, zero runt tails)
EVENT_MAX_GIF_DELAY_MS = 30_000 # AC6951C int16_t GIF timer caps effective_ms at 32,767 ms (0x1E293E4); split holds <= 30.0 s
EVENT_FIREWORK_PHASE_S = 0.80   # open celebration GIF on a bright multi-rocket burst at frame 0 (00:00:00)
EVENT_SCROLL_MARGIN = 4     # extra 4 px of travel: 2 px before entering, 2 px after leaving
EVENT_COUNT_STEP_MS = 50    # 20 fps grid for exact 20 px/s marquee travel
EVENTS_FILE = DATA_DIR / "events.json"
EVENT_ICONS = ["gift", "tree", "cake", "case", "heart", "star", "balloon"]
EVENTS_DEFAULT = {
    "active": False, "font": "pixel", "color": "ffb020", "duration": EVENT_DEFAULT_SCREEN_S,
    "countdown_lead_min": EVENT_DEFAULT_COUNTDOWN_LEAD_MIN,
    "items": [], "last_key": "", "last_attempt": 0, "last_push": 0, "was_connected": False,
}


EVENT_CELEBRATE_S = 3600    # celebrate with fireworks + title for 1 h after target moment
# Tiny wrap guard for the final frame. The Events runtime now uploads (stages) the next
# screen to the panel's flash slot while the current local GIF is playing and switches it
# with a tiny SHOW_IMG/SHOW_GIF command at the screen boundary. The old 3 s / 12 s hold
# tails looked like a frozen screen whenever a slow BLE upload arrived late; only a short
# 200 ms guard remains so a show command delayed by BLE jitter cannot wrap the GIF to
# frame 0 (which visually restarted the title from a lone "Н"). It is not part of the
# logical screen duration.
EVENT_LIVE_HOLD_MS = 200   # safety tail after the live countdown screen GIF
EVENT_ROTATE_HOLD_MS = 200  # safety tail after a days/title GIF (and legacy preview hold)
EVENT_HOLD_STEP_MS = 200


def normalize_event_screen_s(value, default: int = EVENT_DEFAULT_SCREEN_S) -> int:
    """Clamp the Events screen interval ("Смена экранов, с") to an integer 5..60 seconds."""
    if value is None or value == "" or isinstance(value, bool):
        return int(default)
    try:
        n = int(round(float(value)))
    except (TypeError, ValueError):
        return int(default)
    return max(EVENT_MIN_SCREEN_S, min(EVENT_MAX_SCREEN_S, n))


def normalize_event_countdown_lead_min(value, default: int = EVENT_DEFAULT_COUNTDOWN_LEAD_MIN) -> int:
    """Clamp "Непрерывный отсчёт, мин до события" to an integer 0..120 minutes (0 = off)."""
    if value is None or value == "" or isinstance(value, bool):
        return int(default)
    try:
        n = int(round(float(value)))
    except (TypeError, ValueError):
        return int(default)
    return max(EVENT_MIN_COUNTDOWN_LEAD_MIN, min(EVENT_MAX_COUNTDOWN_LEAD_MIN, n))


def _append_event_hold(frames: list[Image.Image], delays: list[int], hold_ms: int) -> None:
    if not frames or hold_ms <= 0:
        return
    last = frames[-1]
    left = int(hold_ms)
    while left > 0:
        step = min(EVENT_HOLD_STEP_MS, left)
        frames.append(last)
        delays.append(step)
        left -= step


def is_event_enabled(ev: dict) -> bool:
    """True when an event item is enabled (defaults to True for legacy records)."""
    if not isinstance(ev, dict):
        return False
    val = ev.get("enabled")
    return True if val is None else bool(val)


def enabled_events(items) -> list[dict]:
    """Return only enabled event items while preserving their relative order."""
    return [ev for ev in (items or []) if is_event_enabled(ev)]


def load_events() -> dict:
    st = _state_load(EVENTS_FILE, EVENTS_DEFAULT)
    items = []
    raw_items = st.get("items")
    if not isinstance(raw_items, list):
        raw_items = []
    for it in raw_items:
        if not isinstance(it, dict) or not str(it.get("name") or "").strip():
            continue
        dt = str(it.get("date") or "").strip()
        if len(dt) != 10:
            continue
        try:
            date.fromisoformat(dt)
        except ValueError:
            continue
        icon = it.get("icon") if it.get("icon") in EVENT_ICONS else "gift"
        hh, mm = _hm(str(it.get("time") or "00:00"), (0, 0))
        items.append({
            "id": str(it.get("id") or f"ev{len(items)+1}"),
            "name": str(it.get("name")).strip()[:40],
            "date": dt,
            "time": f"{hh:02d}:{mm:02d}",
            "icon": icon,
            "color": str(it.get("color") or "").strip().lstrip("#")[:6],
            "yearly": bool(it.get("yearly", False)),
            "enabled": is_event_enabled(it),
        })
    st["items"] = items
    st["font"] = kfonts.normalize_font(st.get("font"))
    st["color"] = str(st.get("color") or "ffb020").lstrip("#")[:6]
    # Migration of legacy events.json: old files without duration get the new 8 s default,
    # older 3..30 values are clamped to the current 5..60 range. Old files without
    # countdown_lead_min get the default 10-minute continuous countdown window; an explicit
    # 0 disables the continuous mode and keeps the legacy rotation.
    st["duration"] = normalize_event_screen_s(st.get("duration"), EVENT_DEFAULT_SCREEN_S)
    st["countdown_lead_min"] = normalize_event_countdown_lead_min(
        st.get("countdown_lead_min"), EVENT_DEFAULT_COUNTDOWN_LEAD_MIN,
    )
    st["active"] = bool(st.get("active", False))
    # rotation runtime (no wall-clock assumption: each event may last differently long)
    if "idx" not in st:
        st["idx"] = 0
    try:
        st["idx"] = max(0, int(st.get("idx") or 0))
    except (TypeError, ValueError):
        st["idx"] = 0
    for k in ("shown_at", "last_attempt", "last_push"):
        try:
            st[k] = float(st.get(k) or 0)
        except (TypeError, ValueError):
            st[k] = 0.0
    return st


def save_events(st: dict) -> None:
    _state_save(EVENTS_FILE, st)


def _naive_local_dt(now: Optional[datetime]) -> datetime:
    if now is None:
        return datetime.now()
    if isinstance(now, datetime):
        return now.replace(tzinfo=None) if now.tzinfo is not None else now
    return datetime.combine(now, datetime.min.time())


def _date_for_year(yr: int, month: int, day: int) -> date:
    try:
        return date(yr, month, day)
    except ValueError:
        return date(yr, 2, 28)


def event_target_datetime(event: dict, now: datetime) -> datetime:
    """Target date+time; when ``yearly`` is enabled, rolls to the next year right after 1 h of celebration."""
    now = _naive_local_dt(now)
    d = date.fromisoformat(event["date"])
    h, m = _hm(str(event.get("time") or "00:00"), (0, 0))
    if not event.get("yearly"):
        return datetime(d.year, d.month, d.day, h, m)
    start_yr = max(d.year, now.year - 1)
    end_yr = max(d.year, now.year) + 3
    for yr in range(start_yr, end_yr):
        cd = _date_for_year(yr, d.month, d.day)
        cand = datetime(cd.year, cd.month, cd.day, h, m)
        if (cand - now).total_seconds() >= -float(EVENT_CELEBRATE_S):
            return cand
    cd = _date_for_year(max(d.year, now.year) + 1, d.month, d.day)
    return datetime(cd.year, cd.month, cd.day, h, m)


def sync_yearly_event_dates(st: dict, now: Optional[datetime] = None) -> bool:
    """Advance stored YYYY-MM-DD of yearly events once their celebration window has ended."""
    now_dt = _naive_local_dt(now)
    changed = False
    for it in st.get("items") or []:
        if not isinstance(it, dict) or not it.get("yearly"):
            continue
        try:
            d = date.fromisoformat(it["date"])
            tgt = event_target_datetime(it, now_dt).date()
            if tgt != d:
                it["date"] = tgt.isoformat()
                changed = True
        except Exception:  # noqa: BLE001
            continue
    if changed:
        save_events(st)
    return changed


def event_target_date(event: dict, today) -> date:
    return event_target_datetime(event, _naive_local_dt(today)).date()


def event_seconds_left(event: dict, now: Optional[datetime] = None) -> float:
    now_dt = _naive_local_dt(now)
    return (event_target_datetime(event, now_dt) - now_dt).total_seconds()


def event_phase(event: dict, now: Optional[datetime] = None) -> tuple[str, int]:
    """Classify event into ('days', N) | ('countdown', sec_left) | ('celebrate', sec_elapsed) | ('past', -days)."""
    ds = event_seconds_left(event, now)
    if ds >= 86400.0:
        return ("days", int(ds // 86400))
    if ds > 0.0:
        return ("countdown", max(1, min(86399, int(math.ceil(ds)))))
    if ds >= -float(EVENT_CELEBRATE_S):
        return ("celebrate", max(0, int(-ds)))
    return ("past", int(ds // 86400))


def event_days_left(event: dict, now) -> int:
    """Whole days remaining to the exact date+time target (0 when < 24h or celebrating)."""
    ds = event_seconds_left(event, now)
    if 0.0 <= ds < 86400.0:
        return 0
    if -float(EVENT_CELEBRATE_S) <= ds < 0.0:
        return 0
    return int(ds // 86400)


def sorted_events(items, now: Optional[datetime] = None) -> list[dict]:
    """Climax/celebrating & upcoming events first; truly past events after them (most recent first)."""
    now_dt = _naive_local_dt(now)
    def key(ev: dict):
        try:
            dt_target = event_target_datetime(ev, now_dt)
            ds = (dt_target - now_dt).total_seconds()
        except Exception:  # noqa: BLE001
            return (3, 0.0)
        # Climax window: final 60s of countdown or first 3 min of celebration -> top priority
        if -180.0 <= ds <= 60.0:
            return (0, abs(ds))
        # Active celebration window or upcoming future events (pure local delta, independent of OS TZ)
        if ds >= -float(EVENT_CELEBRATE_S):
            if ds > 0.0:
                return (1, ds)
            return (1, -1.0 + (-ds) / (float(EVENT_CELEBRATE_S) + 1.0))
        return (2, -ds)
    return sorted([dict(e) for e in (items or [])], key=key)


def event_continuous_choice(items, now: Optional[datetime] = None, st: Optional[dict] = None
                            ) -> Optional[tuple[int, dict, float]]:
    """Nearest upcoming enabled event inside the continuous-countdown window: (idx, event, seconds_left).

    ``st`` is the Events state (uses countdown_lead_min, 0 = disabled). Returns None when
    disabled or when no future enabled event is within 0 < seconds_left <= lead_min * 60.
    """
    now_dt = _naive_local_dt(now)
    st = st if isinstance(st, dict) else {}
    lead = normalize_event_countdown_lead_min(
        st.get("countdown_lead_min"), EVENT_DEFAULT_COUNTDOWN_LEAD_MIN,
    )
    if lead <= 0:
        return None
    window = float(lead) * 60.0
    best: Optional[tuple[int, dict, float]] = None
    for i, ev in enumerate(items or []):
        if not isinstance(ev, dict) or not is_event_enabled(ev):
            continue
        try:
            ds = event_seconds_left(ev, now_dt)
        except Exception:  # noqa: BLE001
            continue
        if 0.0 < ds <= window + 1e-6:
            if best is None or ds < best[2]:
                best = (i, ev, float(ds))
    return best


def normalize_lang(lang: Optional[str]) -> str:
    """Canonical UI/panel language: ru for ru / ru-RU / ru_RU, otherwise en."""
    raw = str(lang or "en").strip().lower().replace("_", "-")
    return "ru" if raw == "ru" or raw.startswith("ru-") else "en"


def plural_days(n: int, lang: str = "en") -> str:
    """Localized day count: RU день / дня / дней, EN day / days."""
    n = int(n)
    a = abs(n)
    ru = normalize_lang(lang) == "ru"
    if ru:
        if 11 <= a % 100 <= 14:
            word = "дней"
        elif a % 10 == 1:
            word = "день"
        elif a % 10 in (2, 3, 4):
            word = "дня"
        else:
            word = "дней"
    else:
        word = "day" if a == 1 else "days"
    return f"{n} {word}"


def _draw_center(d, text, font, fill, x0=0, width=W, yoff=0):
    bb = d.textbbox((0, 0), text, font=font)
    tw, th = bb[2] - bb[0], bb[3] - bb[1]
    x = x0 + (width - tw) // 2 - bb[0]
    y = (H - th) / 2.0 - bb[1] + yoff
    d.text((x, y), text, font=font, fill=fill)


def _event_term_text(days: int, target_today: bool, lang: str) -> str:
    ru = normalize_lang(lang) == "ru"
    if days < 0:
        return "ПРОШЛО" if ru else "PASSED"
    if days == 0 and target_today:
        return "СЕГОДНЯ!" if ru else "TODAY!"
    return plural_days(days, lang)


def event_term_x(mask_width: int) -> int:
    """Centred x inside the 48 px term box; wider terms start at the box left edge."""
    if mask_width <= EVENT_TERM_W:
        return EVENT_TERM_X0 + (EVENT_TERM_W - mask_width) // 2
    return EVENT_TERM_X0


def _event_days_compose(event: dict, cfg: dict, mask: Image.Image, x: int) -> Image.Image:
    img = Image.new("RGB", (W, H), BLACK)
    accent = _rgb(event.get("color") or cfg.get("color"), AMBER)
    ic = _icon_14(event.get("icon") or "gift", accent)
    img.paste(ic, (EVENT_ICON_X, EVENT_ICON_Y), ic)
    kfonts.paste_strip(img, mask, x, accent, clip_x0=EVENT_TERM_X0, clip_x1=W, y=EVENT_TEXT_Y)
    return img


def _event_days_frame(event: dict, cfg: dict, days: int, target_today: bool = False, lang: str = "en") -> Image.Image:
    txt = _event_term_text(days, target_today, lang)
    mask = event_text_mask(cfg, txt)
    x = event_term_x(mask.width)
    return _event_days_compose(event, cfg, mask, x)


def event_days_scrolls(event: dict, cfg: dict, days: int, target_today: bool = False,
                      lang: str = "en") -> bool:
    txt = _event_term_text(days, target_today, lang)
    return event_text_mask(cfg, txt).width > EVENT_TERM_W


def event_days_scroll_duration(event: dict, cfg: dict, days: int, target_today: bool = False,
                               lang: str = "en") -> float:
    """Full right-to-left marquee cycle (including the 4 px margin) or 0 when static."""
    txt = _event_term_text(days, target_today, lang)
    mask = event_text_mask(cfg, txt)
    if mask.width <= EVENT_TERM_W:
        return 0.0
    return (EVENT_TERM_W + mask.width + EVENT_SCROLL_MARGIN) / EVENT_SCROLL_SPEED


def event_days_screen_duration(event: dict, cfg: dict, days: int, target_today: bool = False,
                               lang: str = "en") -> float:
    """The "N days" screen holds the configured interval, extended to finish a marquee pass."""
    screen_s = float(normalize_event_screen_s(cfg.get("duration")))
    scroll_s = event_days_scroll_duration(event, cfg, days, target_today, lang)
    return max(screen_s, scroll_s) if scroll_s > 0 else screen_s


def _event_days_timed_frames(event: dict, cfg: dict, days: int, target_today: bool = False,
                             lang: str = "en") -> tuple[list[Image.Image], list[int], float]:
    """Timed frames for the icon + day term screen.

    A fitting term stays centered for the whole configured screen interval. A term wider
    than 48 px scrolls in the canonical 16 px face from the right edge to complete
    disappearance on the left at 20 px/s (px/50ms), then holds its final (icon-only)
    frame until the screen interval ends.
    """
    txt = _event_term_text(days, target_today, lang)
    mask = event_text_mask(cfg, txt)
    screen_s = float(normalize_event_screen_s(cfg.get("duration")))
    if mask.width <= EVENT_TERM_W:
        dur = screen_s
        n = max(1, int(round(dur * 1000 / EVENT_FRAME_MS)))
        frame = _event_days_compose(event, cfg, mask, event_term_x(mask.width))
        return [frame] * n, [EVENT_FRAME_MS] * n, dur
    scroll_s = (EVENT_TERM_W + mask.width + EVENT_SCROLL_MARGIN) / EVENT_SCROLL_SPEED
    dur = max(screen_s, scroll_s)
    base_ms = EVENT_COUNT_STEP_MS
    n_scroll = max(1, int(round(scroll_s * 1000 / base_ms)))
    frames: list[Image.Image] = []
    delays: list[int] = []
    x0 = W + 2  # 2 px before the 48 px text window (fully hidden right)
    for i in range(n_scroll):
        frames.append(_event_days_compose(event, cfg, mask, x0 - i))
        delays.append(base_ms)
    extra_ms = max(0, int(round((dur - scroll_s) * 1000)))
    while extra_ms > 0:
        step = min(EVENT_HOLD_STEP_MS, extra_ms)
        frames.append(frames[-1])
        delays.append(step)
        extra_ms -= step
    return frames, delays, sum(delays) / 1000.0


def _event_days_frames(event: dict, cfg: dict, days: int, target_today: bool = False,
                       lang: str = "en", count_frames: int = 1) -> list[Image.Image]:
    """Frames for the icon + days screen; long terms marquee instead of changing font."""
    txt = _event_term_text(days, target_today, lang)
    mask = event_text_mask(cfg, txt)
    n = max(1, int(count_frames))
    if mask.width <= EVENT_TERM_W:
        frame = _event_days_compose(event, cfg, mask, event_term_x(mask.width))
        return [frame] * n
    frames, _delays, _dur = _event_days_timed_frames(event, cfg, days, target_today, lang)
    if n == 1:
        return [frames[0]]
    total = len(frames)
    if n >= total:
        return frames + [frames[-1]] * (n - total)
    idxs = [int(round(i * (total - 1) / float(n - 1))) for i in range(n)]
    return [frames[i] for i in idxs]


def build_event_days_screen_media(event: dict, cfg: dict, days: int, target_today: bool = False,
                                  lang: str = "en", hold_tail: bool = True,
                                  include_sprite: bool = True) -> dict:
    """Media for one standalone "N days" screen (static PNG + RLE GIF or scrolling GIF)."""
    base_frames, base_delays, dur = _event_days_timed_frames(event, cfg, days, target_today, lang)
    scrolls = event_days_scrolls(event, cfg, days, target_today, lang)
    frames, delays, gif = _pack_timed_gif(base_frames, base_delays,
                                          hold_ms=EVENT_ROTATE_HOLD_MS if hold_tail else 0)
    static_png = _encode_png(base_frames[0]) if (not scrolls and base_frames) else b""
    return {
        "gif": gif,
        "png": static_png,
        "scrolls": scrolls,
        "sprite": _sprite_png([base_frames[0]] if not scrolls else frames) if include_sprite else b"",
        "frames": len(frames),
        "interval_ms": 0 if not scrolls else EVENT_COUNT_STEP_MS,
        "total_s": sum(delays) / 1000.0,
        "screen_s": dur,
        "days": days,
    }


def render_event_countdown_frame(event: dict, cfg: dict, rem_sec: int) -> Image.Image:
    """Отсчёт А (< 24 h): exact same 14x14 event icon on left + live tabular HH:MM:SS on right."""
    rem_sec = max(0, min(86399, int(rem_sec)))
    img = Image.new("RGB", (W, H), BLACK)
    accent = _rgb(event.get("color") or cfg.get("color"), AMBER)
    ic = _icon_14(event.get("icon") or "gift", accent)
    img.paste(ic, (EVENT_ICON_X, EVENT_ICON_Y), ic)

    hh = rem_sec // 3600
    mm = (rem_sec % 3600) // 60
    ss = rem_sec % 60
    hms = f"{hh:02d}:{mm:02d}:{ss:02d}"
    col = (255, 85, 70) if (1 <= rem_sec <= 3) else accent

    # Canonical event font at the compact 14 px countdown strike with normal 1 px
    # tracking: 16 px HH:MM:SS is 46 px of ink + 7 gaps = 53 px and would need gap=0
    # (digits touching) to fit the 48 px box. At 14 px it is at most 45 px wide.
    key, _size = event_text_style(cfg)
    mask = kfonts.render_compact_strip_mask(
        hms, size=EVENT_COUNTDOWN_SIZE, font_key=key, panel_h=H, gap=EVENT_COUNTDOWN_GAP,
    )
    x = event_term_x(mask.width)
    kfonts.paste_strip(img, mask, x, col, clip_x0=EVENT_TERM_X0, clip_x1=W, y=EVENT_TEXT_Y)
    return img


_FW_PALETTE: tuple[tuple[int, int, int], ...] = (
    (255, 75, 100),   # ruby pink-red
    (255, 210, 50),   # bright gold
    (45, 245, 155),   # emerald
    (60, 205, 255),   # electric cyan
    (225, 110, 255),  # neon violet
    (255, 140, 35),   # tangerine
)
_FW_ROCKETS: tuple[tuple[float, float, int, int, int, int, float], ...] = (
    # (period_s, offset_s, cx, cy, col_idx, rays, r_max)
    (1.76, 0.00, 12, 5, 0, 14, 9.0),
    (1.76, 0.44, 52, 5, 1, 14, 9.5),
    (1.76, 0.88, 32, 4, 3, 16, 10.0),
    (1.76, 1.32, 22, 6, 2, 12, 8.5),
    (1.76, 0.22, 43, 6, 4, 12, 8.5),
    (1.76, 1.10, 8,  6, 5, 12, 8.0),
    (1.76, 1.54, 56, 6, 0, 12, 8.0),
)
_SPARKLE_PTS: tuple[tuple[int, int], ...] = (
    (2, 2), (5, 13), (61, 2), (58, 13), (10, 1), (53, 1),
    (1, 8), (62, 8), (20, 1), (44, 1), (15, 14), (48, 14),
)


def _add_px(px, x: int, y: int, r: float, g: float, b: float) -> None:
    if 0 <= x < W and 0 <= y < H:
        c = px[x, y]
        px[x, y] = (
            min(255, c[0] + int(r)),
            min(255, c[1] + int(g)),
            min(255, c[2] + int(b)),
        )


def _draw_fireworks_frame(t_sec: float) -> Image.Image:
    im = Image.new("RGB", (W, H), BLACK)
    px = im.load()
    for i, (period, offset, cx, cy, cidx, rays, r_max) in enumerate(_FW_ROCKETS):
        cycle_n = int((t_sec + offset) // period)
        local = ((t_sec + offset) % period) / period
        col = _FW_PALETTE[(cidx + cycle_n) % len(_FW_PALETTE)]
        col2 = _FW_PALETTE[(cidx + 2 + cycle_n) % len(_FW_PALETTE)]
        if local < 0.20:
            p = local / 0.20
            ry = int(round(15.0 - p * (15 - cy)))
            if 0 <= ry < H:
                px[cx, ry] = (255, 250, 210)
            _add_px(px, cx, ry + 1, col[0] * 0.85, col[1] * 0.85, col[2] * 0.85)
            _add_px(px, cx, ry + 2, col[0] * 0.40, col[1] * 0.40, col[2] * 0.40)
        elif local < 0.95:
            p = (local - 0.20) / 0.75
            ease = 1.0 - (1.0 - p) ** 2.2
            fade = max(0.0, 1.0 - (p ** 1.55))
            grav = p * p * 3.2
            if p < 0.18:
                _add_px(px, cx, cy, 255, 255, 240)
                for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1)):
                    _add_px(px, cx + dx, cy + dy, col[0], col[1], col[2])
            for k in range(rays):
                ang = (k / float(rays)) * math.pi * 2.0 + i * 0.5
                ring = 1.0 if (k % 2 == 0) else 0.58
                c = col if (k % 2 == 0) else col2
                dist = ease * r_max * ring
                sx = int(round(cx + math.cos(ang) * dist * 1.18))
                sy = int(round(cy + math.sin(ang) * dist * 0.86 + grav))
                twk = 0.30 if (p > 0.52 and ((k + int(t_sec * 20)) % 3 == 0)) else 1.0
                f = fade * twk
                cr = (255 if p < 0.18 else c[0]) * f
                cg = (248 if p < 0.18 else c[1]) * f
                cb = (215 if p < 0.18 else c[2]) * f
                _add_px(px, sx, sy, cr, cg, cb)
                if ring == 1.0 and p < 0.65:
                    tx = int(round(cx + math.cos(ang) * (dist * 0.78) * 1.18))
                    ty = int(round(cy + math.sin(ang) * (dist * 0.78) * 0.86 + grav * 0.75))
                    _add_px(px, tx, ty, c[0] * f * 0.45, c[1] * f * 0.45, c[2] * f * 0.45)
    return im


def _draw_sparkles_around_text(im: Image.Image, t_sec: float, mask: Image.Image, x_text: int) -> None:
    mpx = mask.load()
    mw, mh = mask.size
    px = im.load()
    for idx, (sx, sy) in enumerate(_SPARKLE_PTS):
        # Keep a 2 px clear halo around every lit character pixel so text stays 100% readable.
        blocked = False
        for dy in range(-2, 3):
            yy = sy + dy - EVENT_TEXT_Y
            if 0 <= yy < mh:
                for dx in range(-2, 3):
                    xx = sx + dx - x_text
                    if 0 <= xx < mw and mpx[xx, yy]:
                        blocked = True
                        break
            if blocked:
                break
        if blocked:
            continue
        s = math.sin(t_sec * 7.0 + idx * 1.6)
        if s > 0.15:
            k = (s - 0.15) / 0.85
            c = _FW_PALETTE[idx % len(_FW_PALETTE)]
            _add_px(px, sx, sy, c[0] * k, c[1] * k, c[2] * k)


def _subsample_timed(frames: list[Image.Image], delays: list[int], stride: int) -> tuple[list[Image.Image], list[int]]:
    """Drop every other frame while keeping the exact total animation duration."""
    stride = max(1, int(stride))
    if stride <= 1 or len(frames) <= 2:
        return list(frames), list(delays)
    indices = list(range(0, len(frames), stride))
    if indices[-1] != len(frames) - 1:
        indices.append(len(frames) - 1)
    out_frames = [frames[i] for i in indices]
    out_delays: list[int] = []
    for j, i in enumerate(indices):
        end_i = indices[j + 1] if j + 1 < len(indices) else len(frames)
        out_delays.append(sum(delays[i:end_i]))
    return out_frames, out_delays


def _encode_timed_gif(frames: list[Image.Image], delays: list[int], max_bytes: int = 25500
                      ) -> tuple[list[Image.Image], list[int], bytes]:
    """Encode timed frames, stepping down fps/colours only if the 25.5 KB GIF cap is hit."""
    for stride in (1, 2, 3, 4, 5, 6, 8, 10, 12, 16, 24, 32):
        fs, ds = _subsample_timed(frames, delays, stride)
        for colors in (16, 8, 4):
            gif = _encode_gif(fs, EVENT_FRAME_MS, n_colors=colors, delays_ms=ds)
            if len(gif) <= max_bytes:
                return fs, ds, gif
    fs, ds = _subsample_timed(frames, delays, 64)
    return fs, ds, _encode_gif(fs, EVENT_FRAME_MS, n_colors=4, delays_ms=ds)


def _merge_identical_timed(
    frames: list[Image.Image],
    delays: list[int],
    max_delay_ms: int = EVENT_MAX_GIF_DELAY_MS,
) -> tuple[list[Image.Image], list[int]]:
    """RLE-merge consecutive identical frames while preserving exact total duration (<= 30 s/frame for AC6951C int16_t)."""
    if len(frames) <= 1:
        return list(frames), list(delays)
    out_f: list[Image.Image] = []
    out_d: list[int] = []
    prev_raw: Optional[bytes] = None
    for fr, d in zip(frames, delays):
        raw = fr.tobytes()
        left = max(1, int(d))
        if out_f and raw == prev_raw:
            room = max(0, max_delay_ms - out_d[-1])
            if room > 0:
                add = min(left, room)
                out_d[-1] += add
                left -= add
        while left > 0:
            step = min(max_delay_ms, left)
            out_f.append(fr)
            out_d.append(step)
            prev_raw = raw
            left -= step
    return out_f, out_d


def _pack_timed_gif(base_frames: list[Image.Image], base_delays: list[int], hold_ms: int = 0,
                    max_bytes: int = 25500) -> tuple[list[Image.Image], list[int], bytes]:
    """Encode logical frames (RLE-merging consecutive duplicates) and append optional hold tail."""
    last_err: tuple[list[Image.Image], list[int], bytes] | None = None
    for stride in (1, 2, 3, 4, 5, 6, 8, 10, 12, 16, 24, 32, 64):
        fs, ds = _subsample_timed(base_frames, base_delays, stride)
        frames, delays = _merge_identical_timed(fs, ds)
        if hold_ms > 0:
            _append_event_hold(frames, delays, hold_ms)
        for colors in (16, 8, 4):
            gif = _encode_gif(frames, EVENT_FRAME_MS, n_colors=colors, delays_ms=delays)
            last_err = (frames, delays, gif)
            if len(gif) <= max_bytes:
                return last_err
    assert last_err is not None
    return last_err


def _event_title_timed_frames(event: dict, cfg: dict) -> tuple[list[Image.Image], list[int], float]:
    """Timed frames for the title screen.

    Short titles (<= 64 px) stay centered for "Смена экранов, с" seconds. Longer
    titles scroll right-to-left at 20 px/s across (64 + text width + 4 px) and only
    finish after the last pixel has completely left the panel on the left.
    """
    accent = _rgb(event.get("color") or cfg.get("color"), AMBER)
    title = event.get("name") or ""
    mask = event_title_mask(cfg, title)
    tw = mask.width
    if tw <= W:
        dur = float(normalize_event_screen_s(cfg.get("duration")))
        n = max(1, int(round(dur * 1000 / EVENT_FRAME_MS)))
        im = Image.new("RGB", (W, H), BLACK)
        kfonts.paste_strip(im, mask, (W - tw) // 2, accent, y=EVENT_TEXT_Y)
        return [im] * n, [EVENT_FRAME_MS] * n, n * EVENT_FRAME_MS / 1000.0
    dur = (W + tw + EVENT_SCROLL_MARGIN) / EVENT_SCROLL_SPEED
    base_ms = EVENT_COUNT_STEP_MS
    n = max(1, int(round(dur * 1000 / base_ms)))
    frames: list[Image.Image] = []
    for i in range(n):
        # 1 px per 50 ms = 20 px/s; starts 2 px off the right edge, ends 2 px off the left.
        x = W + 2 - i
        im = Image.new("RGB", (W, H), BLACK)
        kfonts.paste_strip(im, mask, x, accent, y=EVENT_TEXT_Y)
        frames.append(im)
    return frames, [base_ms] * n, sum([base_ms] * n) / 1000.0


def build_event_title_only_media(event: dict, cfg: dict, hold_tail: bool = True, lang: str = "en",
                                 include_sprite: bool = True) -> dict:
    """Title-only GIF used before the live local '< 24h' countdown interval."""
    base_frames, base_delays, dur = _event_title_timed_frames(event, cfg)
    frames, delays, gif = _pack_timed_gif(
        base_frames, base_delays,
        hold_ms=EVENT_LIVE_HOLD_MS if hold_tail else 0,
    )
    total_s = sum(delays) / 1000.0
    return {
        "gif": gif,
        "sprite": _sprite_png(frames) if include_sprite else b"",
        "frames": len(frames),
        "interval_ms": EVENT_FRAME_MS,
        "total_s": total_s,
        "screen_s": dur,
        "title_s": dur,
        "label": f"событие «{event.get('name') or ''}»" if normalize_lang(lang) == "ru" else f"event “{event.get('name') or ''}”",
    }


def _event_countdown_timed_frames(event: dict, cfg: dict, start_val: int,
                                  count_s: int) -> tuple[list[Image.Image], list[int]]:
    """Local countdown frames: one HH:MM:SS frame per second, no BLE traffic per tick.

    The panel's GIF player honors per-frame GIF delays, so the whole configured screen
    (N seconds, capped to the remaining integer seconds before the target) is encoded
    once as N frames with 1000 ms delays. The GIF never includes a 00:00:00 frame: the
    runtime shows the celebration media at the exact target boundary instead.
    """
    start_val = max(1, min(86399, int(start_val)))
    n = max(1, min(int(count_s), start_val))
    frames = [render_event_countdown_frame(event, cfg, start_val - k) for k in range(n)]
    return frames, [1000] * n


def plan_event_cont_ticks(start_val: int) -> int:
    """Choose balanced continuous-countdown segment length (7..13 s) so no tiny 1..6 s runt
    segment occurs before 00:00:00 and every segment fits <= 3,500 B single-RPC BLE upload."""
    sv = max(1, int(start_val))
    if sv <= EVENT_CONT_MAX_TAIL_S:
        return sv
    if sv <= EVENT_CONT_SEGMENT_S + EVENT_CONT_MAX_TAIL_S - 2:
        return (sv + 1) // 2
    return EVENT_CONT_SEGMENT_S


def build_event_countdown_media(
    event: dict,
    cfg: dict,
    start_val: int,
    count_s: int,
    lang: str = "en",
    hold_tail: bool = True,
    first_delay_ms: Optional[int] = None,
    include_sprite: bool = True,
) -> dict:
    """Pre-rendered live countdown GIF for the panel (ticks locally on AC6951C crystal at 1.000 s)."""
    base_frames, base_delays = _event_countdown_timed_frames(event, cfg, start_val, count_s)
    if first_delay_ms is not None and base_delays:
        base_delays[0] = max(100, min(1500, int(round(first_delay_ms))))
    frames, delays, gif = _pack_timed_gif(
        base_frames, base_delays,
        hold_ms=EVENT_LIVE_HOLD_MS if hold_tail else 0,
    )
    logical_s = sum(base_delays) / 1000.0
    total_s = sum(delays) / 1000.0
    return {
        "gif": gif,
        "sprite": _sprite_png(frames) if include_sprite else b"",
        "frames": len(frames),
        "n_ticks": len(base_frames),
        "start_val": max(1, min(86399, int(start_val))),
        "end_val": max(1, max(1, min(86399, int(start_val))) - len(base_frames) + 1),
        "interval_ms": 1000,
        "total_s": total_s,
        "screen_s": logical_s,
        "frames_delays_ms": list(delays),
        "label": f"событие «{event.get('name') or ''}» · отсчёт" if normalize_lang(lang) == "ru"
                 else f"event “{event.get('name') or ''}” · countdown",
    }


def build_event_celebrate_media(event: dict, cfg: dict, lang: str = "en",
                                include_sprite: bool = True) -> dict:
    """Салют 1 (event arrived!): full-screen fireworks bursts <-> crisp event title with sparkles."""
    ru = normalize_lang(lang) == "ru"
    accent = _rgb(event.get("color") or cfg.get("color"), (255, 210, 60))
    title = (event.get("name") or "").strip() or ("Праздник!" if ru else "Holiday!")
    iv = EVENT_FIREWORK_MS

    # Part 1: 44 frames (3.52 s) of seamless full-screen multi-rocket fireworks (2 * 1.76 s period).
    # Shifted by EVENT_FIREWORK_PHASE_S (0.80 s) so frame 0 (and its SHOW_IMG prime at 00:00:00)
    # illuminates an immediate full-screen burst while preserving the exact 3.52 s periodic loop.
    n_fw = 44
    frames: list[Image.Image] = [
        _draw_fireworks_frame(EVENT_FIREWORK_PHASE_S + i * iv / 1000.0) for i in range(n_fw)
    ]

    # Part 2: Event title with shimmering edge sparkles — ALWAYS use the exact same full-size
    # event_title_mask (never shrink font size to squeeze onto 1 line: if > 64 px, scroll it!).
    title_mask = event_title_mask(cfg, title)
    tw = title_mask.width
    if tw <= W:
        x_txt = (W - tw) // 2
        n_txt = 44
        for i in range(n_txt):
            im = Image.new("RGB", (W, H), BLACK)
            kfonts.paste_strip(im, title_mask, x_txt, accent, y=EVENT_TEXT_Y)
            _draw_sparkles_around_text(im, (n_fw + i) * iv / 1000.0, title_mask, x_txt)
            frames.append(im)
    else:
        scroll_s = max(4.0, round((W + tw + EVENT_SCROLL_MARGIN) / EVENT_SCROLL_SPEED, 1))
        n_txt = max(20, int(round(scroll_s * 1000.0 / iv)))
        total_travel = W + tw + EVENT_SCROLL_MARGIN
        for i in range(n_txt):
            frac = i / float(max(1, n_txt - 1))
            x_left = int(round(W + 2 - total_travel * frac))
            im = Image.new("RGB", (W, H), BLACK)
            kfonts.paste_strip(im, title_mask, x_left, accent, y=EVENT_TEXT_Y)
            _draw_sparkles_around_text(im, (n_fw + i) * iv / 1000.0, title_mask, x_left)
            frames.append(im)

    gif = _encode_gif(frames, iv, n_colors=32)
    if len(gif) > 12000 and len(frames) > 8:
        frames = frames[::2]
        iv = iv * 2
        gif = _encode_gif(frames, iv, n_colors=16)
    if len(gif) > 25500 and len(frames) > 8:
        frames = frames[::2]
        iv = iv * 2
        gif = _encode_gif(frames, iv, n_colors=16)
    if len(gif) > 25500:
        gif = _encode_gif(frames, iv, n_colors=8)
    total_s = len(frames) * iv / 1000.0
    return {
        "gif": gif,
        "sprite": _sprite_png(frames) if include_sprite else b"",
        "frames": len(frames),
        "interval_ms": iv,
        "total_s": total_s,
        "phase": "celebrate",
        "label": f"событие «{title}» · салют!" if ru else f"event “{title}” · fireworks!",
    }


def event_title_duration(event: dict, cfg: dict) -> float:
    """Seconds for the title screen.

    Short titles stay static for the configured screen interval; long titles scroll the
    full (64 + text width + 4 px) travel at 20 px/s, i.e. until completely gone left.
    """
    title = event.get("name") or ""
    tw = event_title_mask(cfg, title).width
    if tw <= W:
        return float(normalize_event_screen_s(cfg.get("duration")))
    return (W + tw + EVENT_SCROLL_MARGIN) / EVENT_SCROLL_SPEED


def render_event_title_frame(event: dict, cfg: dict) -> Image.Image:
    """Single centered 64x16 frame for an event title that fits on one line."""
    accent = _rgb(event.get("color") or cfg.get("color"), AMBER)
    title = event.get("name") or ""
    mask = event_title_mask(cfg, title)
    im = Image.new("RGB", (W, H), BLACK)
    kfonts.paste_strip(im, mask, (W - mask.width) // 2, accent, y=EVENT_TEXT_Y)
    return im


def render_event_title_prime_frame(event: dict, cfg: dict) -> Image.Image:
    """Readable 64x16 prime frame for cold BLE GIF uploads: centered when <= 64 px,
    left-aligned at x=1 (first letters immediately visible instead of a 3 s black screen)
    when wider than the panel."""
    accent = _rgb(event.get("color") or cfg.get("color"), AMBER)
    title = event.get("name") or ""
    mask = event_title_mask(cfg, title)
    im = Image.new("RGB", (W, H), BLACK)
    x = (W - mask.width) // 2 if mask.width <= W else 1
    kfonts.paste_strip(im, mask, x, accent, y=EVENT_TEXT_Y)
    return im


def _event_title_frames(event: dict, cfg: dict, title_s: float) -> list[Image.Image]:
    frames, _delays, _dur = _event_title_timed_frames(event, cfg)
    return frames


def _expand_timed_for_sprite(
    frames: list[Image.Image],
    delays_ms: list[int],
    max_sprite_frames: int = 360,
) -> tuple[list[Image.Image], int]:
    """Expand variable-delay GIF frames onto a uniform canvas interval for /api/panel/live/sprite."""
    if not frames:
        return [Image.new("RGB", (W, H), BLACK)], EVENT_FRAME_MS
    total_ms = max(EVENT_COUNT_STEP_MS, sum(max(20, int(d)) for d in delays_ms))
    has_fast = any(int(d) < 80 for d in delays_ms)
    step_ms = EVENT_COUNT_STEP_MS if (has_fast and total_ms // EVENT_COUNT_STEP_MS <= max_sprite_frames) else EVENT_FRAME_MS
    if total_ms // step_ms > max_sprite_frames:
        step_ms = max(100, int(math.ceil(total_ms / float(max_sprite_frames) / 50.0)) * 50)
    out: list[Image.Image] = []
    for fr, d in zip(frames, delays_ms):
        reps = max(1, int(round(max(20, int(d)) / float(step_ms))))
        out.extend([fr] * reps)
    return out, step_ms


def _encode_segmented_timed_gif(
    segments: list[tuple[list[Image.Image], list[int]]],
    hold_ms: int = 0,
    max_bytes: int = 25500,
) -> tuple[list[Image.Image], list[int], bytes]:
    """Encode multi-screen GIFs while RLE-merging static holds (<= 30,000 ms/frame for AC6951C
    int16_t timer safety) and subsampling each scrolling screen independently so every scrolling
    title/term preserves its final full-exit blank frame before the next screen."""
    active_segs = [(fs, ds) for fs, ds in segments if fs]
    if not active_segs:
        blank = Image.new("RGB", (W, H), BLACK)
        return [blank], [EVENT_FRAME_MS], _encode_gif([blank], EVENT_FRAME_MS, n_colors=4)
    last_out: tuple[list[Image.Image], list[int], bytes] | None = None
    for stride in (1, 2, 3, 4, 5, 6, 8, 10, 12, 16, 24, 32, 64):
        frames: list[Image.Image] = []
        delays: list[int] = []
        for seg_f, seg_d in active_segs:
            # Keep 1 Hz per-second countdown ticks untouched unless extreme downsampling is needed.
            seg_stride = 1 if (stride < 8 and all(d >= 1000 for d in seg_d)) else stride
            sf, sd = _subsample_timed(seg_f, seg_d, seg_stride)
            sf, sd = _merge_identical_timed(sf, sd)
            frames.extend(sf)
            delays.extend(sd)
        if hold_ms > 0:
            _append_event_hold(frames, delays, hold_ms)
        for colors in (16, 8, 4):
            gif = _encode_gif(frames, EVENT_FRAME_MS, n_colors=colors, delays_ms=delays)
            last_out = (frames, delays, gif)
            if len(gif) <= max_bytes:
                return last_out
    assert last_out is not None
    return last_out


def build_event_full_days_media(
    event: dict,
    cfg: dict,
    days: int,
    target_today: bool = False,
    lang: str = "en",
    hold_tail: bool = True,
    include_sprite: bool = True,
) -> dict:
    """Single compiled GIF for a >=24h / past event: `Title -> Icon & N days` in one <= 25.5 KB
    file so AC6951C transitions from title to days in hardware at 0.000 s (zero mid-event BLE
    upload, zero frozen empty icon, zero 100 ms SHOW_GIF black flash)."""
    ru = normalize_lang(lang) == "ru"
    title_frames, title_delays, title_dur = _event_title_timed_frames(event, cfg)
    day_frames, day_delays, day_dur = _event_days_timed_frames(event, cfg, days, target_today, lang)
    enc_frames, enc_delays, gif = _encode_segmented_timed_gif(
        [(title_frames, title_delays), (day_frames, day_delays)],
        hold_ms=EVENT_ROTATE_HOLD_MS if hold_tail else 0,
    )
    title_scrolls = event_title_mask(cfg, event.get("name") or "").width > W
    days_scrolls = event_days_scrolls(event, cfg, days, target_today, lang)
    prime_png = _encode_png(render_event_title_prime_frame(event, cfg)) if title_scrolls else b""
    if include_sprite:
        sp_frames, sp_iv = _expand_timed_for_sprite(enc_frames, enc_delays)
        sprite = _sprite_png(sp_frames)
        sp_n = len(sp_frames)
    else:
        sprite = b""
        sp_n = len(enc_frames)
        sp_iv = EVENT_FRAME_MS
    if ru:
        day_label = "прошло" if days < 0 else plural_days(days, "ru")
        ev_label = f"событие «{event.get('name') or ''}» · {day_label}"
    else:
        day_label = "passed" if days < 0 else plural_days(days, "en")
        ev_label = f"event “{event.get('name') or ''}” · {day_label}"
    return {
        "gif": gif,
        "prime_png": prime_png,
        "sprite": sprite,
        "sprite_frames": sp_n,
        "sprite_interval_ms": sp_iv,
        "frames": len(enc_frames),
        "interval_ms": EVENT_FRAME_MS,
        "total_s": sum(enc_delays) / 1000.0,
        "screen_s": float(title_dur) + float(day_dur),
        "title_s": float(title_dur),
        "days_s": float(day_dur),
        "days": int(days),
        "title_scrolls": title_scrolls,
        "days_scrolls": days_scrolls,
        "label": ev_label,
    }


def build_event_media(event: dict, cfg: dict, now: Optional[datetime] = None, multi: bool = False, lang: str = "en") -> dict:
    now = _naive_local_dt(now)
    ru = normalize_lang(lang) == "ru"
    phase, val = event_phase(event, now)
    if phase == "celebrate":
        return build_event_celebrate_media(event, cfg, lang)
    count_s = float(normalize_event_screen_s(cfg.get("duration")))
    title_s = event_title_duration(event, cfg)
    title_frames, title_delays, _title_dur = _event_title_timed_frames(event, cfg)
    if phase == "countdown":
        # Preview GIF: exact title screen (never cut short by duration when scrolling), then N
        # per-second HH:MM:SS frames with 1000 ms GIF delays. Inside the continuous countdown
        # window the runtime stays on the countdown screen, so preview mirrors it.
        lead = normalize_event_countdown_lead_min(cfg.get("countdown_lead_min"))
        continuous = False
        try:
            continuous = lead > 0 and 0.0 < event_seconds_left(event, now) <= lead * 60.0 + 1e-6
        except Exception:  # noqa: BLE001
            continuous = False
        cnt_frames, cnt_delays = _event_countdown_timed_frames(event, cfg, val, int(round(count_s)))
        segs = [(cnt_frames, cnt_delays)] if continuous else [(title_frames, title_delays), (cnt_frames, cnt_delays)]
        enc_frames, enc_delays, gif = _encode_segmented_timed_gif(segs)
        hh, mm, ss = val // 3600, (val % 3600) // 60, val % 60
        return {
            "gif": gif,
            "sprite": _sprite_png(enc_frames),
            "frames": len(enc_frames),
            "interval_ms": EVENT_FRAME_MS,
            "total_s": sum(enc_delays) / 1000.0,
            "count_s": count_s,
            "title_s": 0.0 if continuous else title_s,
            "days": 0,
            "phase": "countdown",
            "continuous": continuous,
            "label": (f"событие «{event['name']}» · {hh:02d}:{mm:02d}:{ss:02d}" if ru
                      else f"event “{event['name']}” · {hh:02d}:{mm:02d}:{ss:02d}"),
        }

    days = val
    day_frames, day_delays, _day_dur = _event_days_timed_frames(event, cfg, days, False, lang)
    enc_frames, enc_delays, gif = _encode_segmented_timed_gif(
        [(title_frames, title_delays), (day_frames, day_delays)],
        hold_ms=EVENT_ROTATE_HOLD_MS if multi else 0,
    )
    total_s = sum(enc_delays) / 1000.0
    sprite = _sprite_png(enc_frames)
    if ru:
        day_label = "прошло" if days < 0 else plural_days(days, "ru")
        ev_label = f"событие «{event['name']}» · {day_label}"
    else:
        day_label = "passed" if days < 0 else plural_days(days, "en")
        ev_label = f"event “{event['name']}” · {day_label}"
    return {"gif": gif, "sprite": sprite, "frames": len(enc_frames), "interval_ms": EVENT_FRAME_MS,
            "total_s": total_s, "count_s": count_s, "title_s": title_s, "days": days,
            "phase": phase, "label": ev_label}


# =========================================================================== reminders

REMINDERS_FILE = DATA_DIR / "reminders.json"
REMINDERS_DEFAULT = {"font": kfonts.DEFAULT_FONT, "items": []}


def load_reminders() -> dict:
    st = _state_load(REMINDERS_FILE, REMINDERS_DEFAULT)
    global_font = kfonts.normalize_font(st.get("font"))
    items = []
    for it in st.get("items") if isinstance(st.get("items"), list) else []:
        if not isinstance(it, dict):
            continue
        text = str(it.get("text") or "").strip()
        if not text:
            continue
        repeat = it.get("repeat") if it.get("repeat") in ("once", "daily", "weekdays", "interval") else "daily"
        item = {
            "id": str(it.get("id") or f"rem{len(items)+1}"),
            "text": text[:80],
            "time": str(it.get("time") or "12:00")[:5],
            "repeat": repeat,
            "interval_min": max(15, min(720, int(it.get("interval_min", 120) or 120))),
            "window_start": str(it.get("window_start") or "09:00")[:5],
            "window_end": str(it.get("window_end") or "21:00")[:5],
            "date": str(it.get("date") or "")[:10],
            "color": str(it.get("color") or "ffb020").lstrip("#")[:6],
            "duration": max(5, min(300, int(it.get("duration", 45) or 45))),
            "font": kfonts.normalize_font(it.get("font") or global_font),
            "enabled": bool(it.get("enabled", True)),
            "last_fired": str(it.get("last_fired") or ""),
        }
        items.append(item)
    st["font"] = global_font
    st["items"] = items
    return st


def save_reminders(st: dict) -> None:
    _state_save(REMINDERS_FILE, st)


def _hm(s: str, fallback=(12, 0)) -> tuple[int, int]:
    try:
        h, m = s.split(":")
        return max(0, min(23, int(h))), max(0, min(59, int(m)))
    except Exception:  # noqa: BLE001
        return fallback


def reminder_slot(item: dict, now: datetime) -> Optional[datetime]:
    """Start of the most recent scheduled slot for this reminder (today)."""
    repeat = item.get("repeat", "daily")
    if repeat == "interval":
        ws = now.replace(hour=_hm(item.get("window_start", "09:00"), (9, 0))[0],
                         minute=_hm(item.get("window_start", "09:00"), (9, 0))[1], second=0, microsecond=0)
        we = now.replace(hour=_hm(item.get("window_end", "21:00"), (21, 0))[0],
                         minute=_hm(item.get("window_end", "21:00"), (21, 0))[1], second=0, microsecond=0)
        if now < ws or now > we:
            return None
        step = max(15, int(item.get("interval_min", 120))) * 60
        k = int((now - ws).total_seconds() // step)
        return ws + timedelta(seconds=k * step)
    h, m = _hm(item.get("time", "12:00"))
    slot = now.replace(hour=h, minute=m, second=0, microsecond=0)
    if repeat == "weekdays" and slot.weekday() >= 5:
        return None
    if repeat == "once":
        d = item.get("date") or ""
        if d and d != now.strftime("%Y-%m-%d"):
            return None
    return slot if slot <= now else None


def reminder_due(item: dict, now: datetime, grace_s: int = 300) -> bool:
    if not item.get("enabled", True):
        return False
    slot = reminder_slot(item, now)
    if slot is None:
        return False
    key = slot.strftime("%Y-%m-%d %H:%M")
    if item.get("last_fired") == key:
        return False
    return 0 <= (now - slot).total_seconds() <= grace_s


def _reminder_mask(item: dict, default_font: str = kfonts.DEFAULT_FONT) -> Image.Image:
    fkey = kfonts.normalize_font(item.get("font") or default_font)
    return kfonts.render_strip_mask(item.get("text") or "", size=kfonts.FIXED_FONT_SIZE,
                                    font_key=fkey, panel_h=H)


def _reminder_frame(item: dict, offset: int, shake: bool, default_font: str = kfonts.DEFAULT_FONT) -> Image.Image:
    img = Image.new("RGB", (W, H), BLACK)
    bell = _icon_12_bell(shake)
    img.paste(bell, (1, 2), bell)
    color = _rgb(item.get("color"), AMBER)
    mask = _reminder_mask(item, default_font=default_font)
    tw = mask.width
    x0, rw = 15, 49
    tx = (x0 + (rw - tw) // 2) if tw <= rw else (x0 - offset)
    kfonts.paste_strip(img, mask, tx, color, clip_x0=x0, clip_x1=W)
    return img


def build_reminder_media(item: dict, default_font: str = kfonts.DEFAULT_FONT) -> dict:
    text = item.get("text") or ""
    tw = _reminder_mask(item, default_font=default_font).width
    frames: list[Image.Image] = []
    if tw <= 49:
        for i in range(12):
            frames.append(_reminder_frame(item, 0, (i % 4) < 2, default_font=default_font))
    else:
        for i in range(10):
            frames.append(_reminder_frame(item, 0, (i % 4) < 2, default_font=default_font))
        max_off = tw - 49 + 4
        off = 0
        while off < max_off:
            # 2 px per 120 ms frame (~16.7 px/s): readable marquee revealing the whole line.
            frames.append(_reminder_frame(item, off, (len(frames) // 4) % 2 == 0, default_font=default_font))
            off += 2
        for _ in range(8):
            frames.append(_reminder_frame(item, max_off, True, default_font=default_font))
    gif = _encode_gif(frames, 120)
    return {"gif": gif, "sprite": _sprite_png(frames), "frames": len(frames),
            "interval_ms": 120, "duration": int(item.get("duration", 45)),
            "label": f"напоминание «{text[:18]}»"}


# =========================================================================== finance

FINANCE_FILE = DATA_DIR / "finance.json"
FINANCE_CATALOG = [
    {"id": "usd", "type": "currency", "code": "USD", "name": "USD / RUB", "enabled": True},
    {"id": "eur", "type": "currency", "code": "EUR", "name": "EUR / RUB", "enabled": True},
    {"id": "cny", "type": "currency", "code": "CNY", "name": "CNY / RUB", "enabled": False},
    {"id": "gbp", "type": "currency", "code": "GBP", "name": "GBP / RUB", "enabled": False},
    {"id": "btc", "type": "crypto", "code": "BTC", "name": "BTC / USD", "enabled": True, "cg": "bitcoin"},
    {"id": "eth", "type": "crypto", "code": "ETH", "name": "ETH / USD", "enabled": False, "cg": "ethereum"},
    {"id": "ton", "type": "crypto", "code": "TON", "name": "TON / USD", "enabled": False, "cg": "the-open-network"},
    {"id": "sol", "type": "crypto", "code": "SOL", "name": "SOL / USD", "enabled": False, "cg": "solana"},
]
FINANCE_DEFAULT = {
    "active": False, "rotate_s": 5, "refresh_min": 10, "items": [], "cache": {},
    "started_at": 0, "last_key": "", "last_attempt": 0, "last_push": 0, "was_connected": False,
}


def load_finance() -> dict:
    st = _state_load(FINANCE_FILE, FINANCE_DEFAULT)
    raw = {str(it.get("id")): it for it in (st.get("items") or []) if isinstance(it, dict)}
    items = []
    for cat in FINANCE_CATALOG:
        c = dict(cat)
        if cat["id"] in raw:
            c["enabled"] = bool(raw[cat["id"]].get("enabled", cat["enabled"]))
        items.append(c)
    st["items"] = items
    try:
        st["rotate_s"] = max(2, min(60, int(st.get("rotate_s", 5))))
    except (TypeError, ValueError):
        st["rotate_s"] = 5
    try:
        st["refresh_min"] = max(1, min(240, int(st.get("refresh_min", 10))))
    except (TypeError, ValueError):
        st["refresh_min"] = 10
    st["active"] = bool(st.get("active", False))
    if not isinstance(st.get("cache"), dict):
        st["cache"] = {}
    return st


def save_finance(st: dict) -> None:
    _state_save(FINANCE_FILE, st)


def _http_json(url: str, timeout: float = 10.0) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "kLed/0.6 (+finance)"})
    with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310
        return json.loads(r.read().decode("utf-8"))


def _http_bytes(url: str, timeout: float = 10.0) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "kLed/0.6 (+finance)"})
    with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310
        return r.read()


def _cbr_rates(day: date) -> dict[str, float]:
    url = "https://www.cbr.ru/scripts/XML_daily.asp?date_req=" + day.strftime("%d/%m/%Y")
    root = ET.fromstring(_http_bytes(url))
    out = {}
    for v in root.findall("Valute"):
        code = (v.findtext("CharCode") or "").strip().upper()
        val = (v.findtext("Value") or "0").replace(",", ".")
        nom = (v.findtext("Nominal") or "1").replace(",", ".")
        try:
            out[code] = float(val) / float(nom)
        except (TypeError, ValueError, ZeroDivisionError):
            pass
    return out


def _fetch_finance_sync(items: list[dict], prev_cache: dict) -> dict:
    out = dict(prev_cache or {})
    cur_items = [it for it in items if it.get("enabled")]
    # currencies
    cur_codes = [it["code"] for it in cur_items if it.get("type") == "currency"]
    if cur_codes:
        try:
            today = date.today()
            rates_now = _cbr_rates(today)
            rates_prev = {}
            for back in range(1, 6):
                try:
                    rates_prev = _cbr_rates(today - timedelta(days=back))
                    if rates_prev:
                        break
                except Exception:  # noqa: BLE001
                    continue
            for code in cur_codes:
                if code in rates_now:
                    price = rates_now[code]
                    chg = None
                    if code in rates_prev and rates_prev[code]:
                        chg = (price / rates_prev[code] - 1.0) * 100.0
                    out[code] = {"price": price, "change": chg}
        except Exception:  # noqa: BLE001
            pass
    # crypto
    crypto_ids = {it["cg"]: it["code"] for it in cur_items if it.get("type") == "crypto"}
    if crypto_ids:
        try:
            qs = urllib.parse.urlencode({"ids": ",".join(crypto_ids), "vs_currencies": "usd", "include_24hr_change": "true"})
            raw = _http_json("https://api.coingecko.com/api/v3/simple/price?" + qs)
            for cg, code in crypto_ids.items():
                d = raw.get(cg) or {}
                if d.get("usd") is not None:
                    out[code] = {"price": float(d["usd"]), "change": d.get("usd_24h_change")}
        except Exception:  # noqa: BLE001
            pass
    return out


_finance_fetch_lock = threading.Lock()


async def finance_rates(st: Optional[dict] = None, force: bool = False) -> tuple[dict, bool]:
    """Return ({code: {price, change}}, stale). Refreshes at most every refresh_min minutes."""
    st = st or load_finance()
    cache = dict(st.get("cache") or {})
    fetched_at = float(cache.get("fetched_at") or 0)
    ttl = max(60, int(st.get("refresh_min", 10)) * 60)
    now = time.time()
    if not force and fetched_at and now - fetched_at < ttl and cache.get("rates"):
        return cache.get("rates") or {}, False
    try:
        rates = await asyncio.to_thread(_fetch_finance_sync, st.get("items") or [], cache.get("rates") or {})
        if not rates:
            raise RuntimeError("no rates")
        cache = {"fetched_at": now, "rates": rates}
        st["cache"] = cache
        save_finance(st)
        return rates, False
    except Exception:  # noqa: BLE001
        rates = cache.get("rates") or {}
        return rates, bool(rates)


def _price_candidates(item: dict, value: float) -> list[str]:
    """Compact price strings, most precise first, that fit the 64 px panel."""
    v = float(value)
    a = abs(v)
    if item.get("type") == "crypto":
        if a >= 1_000_000:
            return [f"{v/1_000_000:.1f}M", f"{v/1_000_000:.0f}M"]
        if a >= 10_000:
            return [f"{v/1000:.1f}K", f"{v/1000:.0f}K", f"{v:.0f}"]
        if a >= 1000:
            return [f"{v:.0f}", f"{v/1000:.1f}K"]
        return [f"{v:.2f}", f"{v:.1f}", f"{v:.0f}"]
    if a >= 1000:
        return [f"{v/1000:.1f}K", f"{v/1000:.0f}K", f"{v:.0f}"]
    return [f"{v:.2f}", f"{v:.1f}", f"{v:.0f}"]


FINANCE_SIZES = (16, 14, 12, 10, 8)


def _finance_chars(item: dict, price: Optional[float], change: Optional[float], stale: bool,
                   price_text: Optional[str] = None):
    ticker = str(item.get("code") or "?")[:4]
    tcol = CYAN if item.get("type") == "currency" else GOLD
    if price_text is not None:
        ptxt = price_text
    elif price is None:
        ptxt = "--"
    else:
        ptxt = _price_candidates(item, float(price))[0]
    pcol = AMBER_L if stale else WHITE
    chars: list[tuple[str, tuple[int, int, int]]] = [(ch, tcol) for ch in ticker]
    chars.append((" ", WHITE))
    chars.extend((ch, pcol) for ch in ptxt)
    if change is not None:
        acol = GREEN if change >= 0 else RED
        chars.append((" ", WHITE))
        chars.append(("▲" if change >= 0 else "▼", acol))
    return chars


def _finance_strip_sized(chars, size: int) -> Image.Image:
    text = "".join(ch for ch, _ in chars)
    glyphs = kfonts.rasterize_compact_glyph_rows(text, size=size, font_key="pixel", panel_h=H)
    widths = [len(g[0]) if g else 0 for g in glyphs]
    total = sum(widths) + max(0, len(chars) - 1)
    strip = Image.new("RGB", (max(1, total), H), BLACK)
    px = strip.load()
    x0 = 0
    for g, col, gw in zip(glyphs, (c for _, c in chars), widths):
        for y, row in enumerate(g):
            if 0 <= y < H:
                for x, bit in enumerate(row):
                    if bit:
                        px[x0 + x, y] = col
        x0 += gw + 1
    return strip


def _finance_layout(item: dict, price: Optional[float], change: Optional[float],
                    stale: bool) -> tuple[Image.Image, int]:
    """Largest static finance layout that fits 64 px (same canonical font, compact strikes)."""
    candidates = ["--"] if price is None else _price_candidates(item, float(price))
    best: tuple[Image.Image, int] | None = None
    for ptxt in candidates:
        chars = _finance_chars(item, price, change, stale, price_text=ptxt)
        for size in FINANCE_SIZES:
            strip = _finance_strip_sized(chars, size)
            best = (strip, size)
            if strip.width <= W:
                return best
    return best or (Image.new("RGB", (1, H), BLACK), FINANCE_SIZES[-1])


def _finance_strip(item: dict, price: Optional[float], change: Optional[float], stale: bool) -> Image.Image:
    return _finance_layout(item, price, change, stale)[0]


def render_finance_frame(item: dict, price: Optional[float], change: Optional[float],
                         stale: bool = False, scroll_offset: int = 0) -> Image.Image:
    """Static finance line fitted in the canonical face (never scrolls)."""
    img = Image.new("RGB", (W, H), BLACK)
    strip = _finance_strip(item, price, change, stale)
    x = (W - strip.width) // 2
    img.paste(strip, (x, 0))
    return img


def build_finance_media(item: dict, price: Optional[float], change: Optional[float],
                        stale: bool = False) -> dict:
    """Static single-frame finance media (no horizontal scroll)."""
    frames = [render_finance_frame(item, price, change, stale)]
    return {
        "gif": _encode_gif(frames, 120),
        "sprite": _sprite_png(frames),
        "frames": 1,
        "interval_ms": 0,
        "scrolls": False,
        "label": finance_label(item, price, change),
    }


def finance_label(item: dict, price: Optional[float], change: Optional[float]) -> str:
    if price is None:
        return f"финансы · {item.get('code')} · нет данных"
    s = f"финансы · {item.get('name') or item.get('code')} · {_price_candidates(item, price)[0]}"
    if change is not None:
        s += " ▲" if change >= 0 else " ▼"
    return s



# =========================================================================== alarm

ALARMS_FILE = DATA_DIR / "alarms.json"
ALARM_ANIMATIONS = [
    {"id": "horizon", "name": "Горизонт"},
    {"id": "stars", "name": "Звёзды → рассвет"},
    {"id": "sun_digits", "name": "Солнце + цифры"},
    {"id": "waves", "name": "Волны"},
]
ALARM_ANIM_IDS = [a["id"] for a in ALARM_ANIMATIONS]
ALARMS_DEFAULT = {
    "enabled": True,
    "alarms": [{"id": "a1", "time": "07:00", "days": [1, 2, 3, 4, 5], "enabled": False,
                "sunrise_min": 20, "animation": "sun_digits", "brightness": 70}],
    "runtime": {"active_id": None, "phase": None, "started_at": 0, "last_step": -1,
                "ring_until": 0, "fired_key": ""},
}


def load_alarms() -> dict:
    raw = _state_load(ALARMS_FILE, ALARMS_DEFAULT)
    st = {k: v for k, v in raw.items() if k not in ("night_off", "night_start", "night_end")}
    st["alarms"] = [a for a in (st.get("alarms") or []) if isinstance(a, dict)]
    st["enabled"] = bool(st.get("enabled", True))
    if not isinstance(st.get("runtime"), dict):
        st["runtime"] = dict(ALARMS_DEFAULT["runtime"])
    else:
        st["runtime"].pop("night_applied", None)
    return st


def save_alarms(st: dict) -> None:
    clean = {k: v for k, v in st.items() if k not in ("night_off", "night_start", "night_end")}
    _state_save(ALARMS_FILE, clean)


# ---- Sleep mode: automatic panel screen off/on schedule (independent from alarms)
SLEEP_FILE = DATA_DIR / "sleep.json"
SLEEP_DEFAULT = {
    "enabled": True,
    "sleep_at": "00:30",
    "wake_at": "07:00",
    "days": [0, 1, 2, 3, 4, 5, 6],
    "dim_min": 0,
    "restore_last": True,
    "runtime": {"mode": "awake", "sleep_applied": False, "dim_level": -1, "last_key": ""},
}


def load_sleep() -> dict:
    """Load Sleep schedule. On first run migrates legacy night_* fields from alarms.json."""
    if not SLEEP_FILE.exists():
        legacy = {}
        try:
            if ALARMS_FILE.exists():
                raw = json.loads(ALARMS_FILE.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    legacy = raw
        except Exception:  # noqa: BLE001
            legacy = {}
        st = {"enabled": bool(legacy.get("night_off", True)),
              "sleep_at": str(legacy.get("night_start") or "00:30")[:5],
              "wake_at": str(legacy.get("night_end") or "07:00")[:5],
              "days": [0, 1, 2, 3, 4, 5, 6],
              "dim_min": 0,
              "restore_last": True,
              "runtime": dict(SLEEP_DEFAULT["runtime"])}
        save_sleep(st)
        return st
    st = _state_load(SLEEP_FILE, SLEEP_DEFAULT)
    st["enabled"] = bool(st.get("enabled", True))
    for k, fb in (("sleep_at", "00:30"), ("wake_at", "07:00")):
        v = str(st.get(k) or fb)
        hh, mm = _hm(v, _hm(fb, (0, 30)))
        st[k] = f"{hh:02d}:{mm:02d}"
    days = []
    for d in (st.get("days") if isinstance(st.get("days"), list) else []):
        try:
            di = int(d)
            if 0 <= di <= 6 and di not in days:
                days.append(di)
        except (TypeError, ValueError):
            pass
    st["days"] = sorted(days) if (st.get("days") is not None and len(days) > 0) else ([0, 1, 2, 3, 4, 5, 6] if st.get("days") is None else days)
    try:
        st["dim_min"] = max(0, min(60, int(st.get("dim_min", 0) or 0)))
    except (TypeError, ValueError):
        st["dim_min"] = 0
    st["restore_last"] = bool(st.get("restore_last", True))
    rt = st.get("runtime") if isinstance(st.get("runtime"), dict) else {}
    base_rt = dict(SLEEP_DEFAULT["runtime"])
    base_rt.update(rt)
    if base_rt.get("mode") not in ("awake", "dim", "off"):
        base_rt["mode"] = "awake"
    st["runtime"] = base_rt
    return st


def save_sleep(st: dict) -> None:
    _state_save(SLEEP_FILE, st)


def sleep_window_state(now: datetime, st: dict) -> tuple[str, float]:
    """Return ('awake'|'dim'|'off', dim_progress) for the Sleep schedule at local `now`.

    Day-of-week mask follows the wake-up day (Mon=0..Sun=6, same as alarms):
    e.g. days=[0..4] means bedtime Sun–Thu -> wake Mon–Fri.
    """
    if not st.get("enabled", True):
        return "awake", 0.0
    days = []
    for d in (st.get("days") if isinstance(st.get("days"), list) else []):
        try:
            di = int(d)
            if 0 <= di <= 6 and di not in days:
                days.append(di)
        except (TypeError, ValueError):
            pass
    if not days:
        return "awake", 0.0
    sh, sm = _hm(str(st.get("sleep_at") or "00:30"), (0, 30))
    wh, wm = _hm(str(st.get("wake_at") or "07:00"), (7, 0))
    sleep_min, wake_min = sh * 60 + sm, wh * 60 + wm
    dur_min = (wake_min - sleep_min) % 1440
    if dur_min == 0:
        return "awake", 0.0
    dim_min = max(0, min(60, int(st.get("dim_min", 0) or 0)))
    day0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
    for k in range(-1, 3):
        wake_day = day0 + timedelta(days=k)
        if wake_day.weekday() not in days:
            continue
        wake_dt = wake_day + timedelta(minutes=wake_min)
        start_dt = wake_dt - timedelta(minutes=dur_min)
        if start_dt <= now < wake_dt:
            return "off", 0.0
        if dim_min > 0:
            dim_start = start_dt - timedelta(minutes=dim_min)
            if dim_start <= now < start_dt:
                prog = (now - dim_start).total_seconds() / float(dim_min * 60)
                return "dim", max(0.0, min(1.0, prog))
    return "awake", 0.0


def next_sleep_event(now: datetime, st: dict) -> Optional[tuple[datetime, str]]:
    """Return the next (datetime, 'sleep'|'wake') event for the Sleep schedule."""
    if not st.get("enabled", True):
        return None
    days = [int(d) for d in (st.get("days") if isinstance(st.get("days"), list) else []) if str(d).isdigit()]
    if not days:
        return None
    sh, sm = _hm(str(st.get("sleep_at") or "00:30"), (0, 30))
    wh, wm = _hm(str(st.get("wake_at") or "07:00"), (7, 0))
    sleep_min, wake_min = sh * 60 + sm, wh * 60 + wm
    dur_min = (wake_min - sleep_min) % 1440
    if dur_min == 0:
        return None
    day0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
    events = []
    for k in range(0, 10):
        wake_day = day0 + timedelta(days=k)
        if wake_day.weekday() not in days:
            continue
        wake_dt = wake_day + timedelta(minutes=wake_min)
        start_dt = wake_dt - timedelta(minutes=dur_min)
        if start_dt > now:
            events.append((start_dt, "sleep"))
        if wake_dt > now:
            events.append((wake_dt, "wake"))
    if not events:
        return None
    events.sort(key=lambda x: x[0])
    return events[0]


ALARM_FRAME_MS = 140
ALARM_LOOP_FRAMES = 20


def _draw_sunrise_sun(
    px,
    cx: int,
    cy: int,
    p: float,
    anim_phase: float = 0.0,
    ring: bool = False,
    with_rays: bool = True,
) -> None:
    """Crisp 4-way mirror-symmetric pixel sun with smoothly shimmering cardinal & diagonal rays."""
    p = max(0.0, min(1.0, float(p)))
    small = (p < 0.30) and not ring
    r2 = 5 if small else 10          # 5x5 round disc (3-5-5-5-3) -> 7x7 round disc (3-5-7-7-7-5-3)
    rim2 = 10 if small else 17
    disc_k = 1.0 if ring else min(1.0, 0.42 + 0.58 * p)
    core_col = (255, 248, 196)
    body_col = (255, 206, 68)
    rim_col = (34, 16, 44)

    for dy in range(-5, 6):
        y = cy + dy
        if not (0 <= y < H):
            continue
        for dx in range(-5, 6):
            x = cx + dx
            if not (0 <= x < W):
                continue
            d2 = dx * dx + dy * dy
            if d2 <= 2:
                px[x, y] = _mix(px[x, y], core_col, disc_k)
            elif d2 <= r2:
                px[x, y] = _mix(px[x, y], body_col, disc_k)
            elif d2 <= rim2:
                px[x, y] = _mix(px[x, y], rim_col, 0.55 * disc_k)

    if not with_rays or (p < 0.32 and not ring):
        return

    rk = 1.0 if ring else min(1.0, (p - 0.32) / 0.52)
    ang = anim_phase * math.pi * 2.0
    w_card = 0.55 + 0.45 * math.sin(ang)
    w_diag = 0.55 + 0.45 * math.sin(ang + math.pi)
    ray_col = (255, 232, 130) if ring else (255, 205, 82)
    d_inner = 4 if small else 5
    d_outer = 5 if small else 6

    # 4 cardinal rays (N, S, W, E) — exact integer mirror symmetry
    for dx, dy in ((0, -1), (0, 1), (-1, 0), (1, 0)):
        x1, y1 = cx + dx * d_inner, cy + dy * d_inner
        if 0 <= x1 < W and 0 <= y1 < H:
            px[x1, y1] = _mix(px[x1, y1], ray_col, rk * (0.58 + 0.42 * w_card))
        if (p >= 0.55 or ring) and w_card > 0.36:
            x2, y2 = cx + dx * d_outer, cy + dy * d_outer
            if 0 <= x2 < W and 0 <= y2 < H:
                px[x2, y2] = _mix(px[x2, y2], ray_col, rk * w_card * (0.95 if ring else 0.78))

    # 4 diagonal rays (NW, NE, SW, SE) — scaled by 1/sqrt(2) -> (±4, ±4) matches r=5..6 circle!
    d_diag = 3 if small else 4
    for dx, dy in ((-1, -1), (1, -1), (-1, 1), (1, 1)):
        xd, yd = cx + dx * d_diag, cy + dy * d_diag
        if 0 <= xd < W and 0 <= yd < H:
            px[xd, yd] = _mix(px[xd, yd], ray_col, rk * (0.45 + 0.55 * w_diag))
        if ring and w_diag > 0.72:
            xd2, yd2 = cx + dx * (d_diag + 1), cy + dy * (d_diag + 1)
            if 0 <= xd2 < W and 0 <= yd2 < H:
                px[xd2, yd2] = _mix(px[xd2, yd2], (255, 245, 175), 0.72 * w_diag)


def _draw_alarm_digits(
    im: Image.Image,
    time_text: str,
    col: tuple[int, int, int],
    colon_k: float = 1.0,
    x0: int = 3,
) -> None:
    """Crisp 1-bit tabular TerminusPixel16-Bold HH:MM at the fixed 16 px strike."""
    s = (time_text or "07:00").strip()[:5]
    strike = kfonts.FIXED_FONT_SIZE
    t_min, _b_max, dig_w = clocks._strike_metrics(strike)
    y_top = 3
    y_base = y_top - t_min
    mask_full = Image.new("L", (W, H), 0)
    colon_pts: list[tuple[int, int]] = []
    x = x0
    for idx, ch in enumerate(s):
        if ch == ":":
            cx = x + 1
            for cy_dot in (y_top + 2, y_top + 3, y_top + 6, y_top + 7):
                if 0 <= cx < W and 0 <= cy_dot < H:
                    colon_pts.append((cx, cy_dot))
            x += 3
        else:
            m, gt, _ = clocks._glyph_mask(strike, ch)
            dx = x + (dig_w - m.width) // 2
            mask_full.paste(255, (dx, y_base + gt), m)
            nxt = s[idx + 1] if (idx + 1) < len(s) else ""
            x += dig_w + (0 if nxt == ":" else 1)

    mpx = mask_full.load()
    px = im.load()
    colon_set = set(colon_pts)
    # 4-connected dark contrast rim so warm digits stay crystal-clear over bright sunrise sky
    for y in range(H):
        for xx in range(min(W, x + 2)):
            if mpx[xx, y] or (xx, y) in colon_set:
                continue
            near = False
            for ddx, ddy in ((-1, 0), (1, 0), (0, -1), (0, 1)):
                nx, ny = xx + ddx, y + ddy
                if 0 <= nx < W and 0 <= ny < H and (mpx[nx, ny] or (nx, ny) in colon_set):
                    near = True
                    break
            if near:
                px[xx, y] = _mix(px[xx, y], (16, 8, 24), 0.62)

    for y in range(H):
        for xx in range(min(W, x + 2)):
            if mpx[xx, y]:
                px[xx, y] = col
    ccol = _mix(px[colon_pts[0][0], colon_pts[0][1]] if colon_pts else BLACK, col, max(0.28, min(1.0, colon_k)))
    for cx_dot, cy_dot in colon_pts:
        px[cx_dot, cy_dot] = ccol


def alarm_frame(
    variant: str,
    p: float,
    time_text: str = "07:00",
    anim_phase: float = 0.0,
    ring: bool = False,
) -> Image.Image:
    p = 1.0 if ring else max(0.0, min(1.0, float(p)))
    ang = anim_phase * math.pi * 2.0
    im = Image.new("RGB", (W, H), BLACK)
    px = im.load()
    if variant == "horizon":
        shimmer = 0.5 + 0.5 * math.sin(ang)
        for y in range(H):
            t = y / (H - 1)
            base = _mix((6, 8, 24), (28, 18, 60), t)
            warm = _mix((120, 28, 80), (255, 175, 64), t)
            k = min(1.0, max(0.0, (p - 0.10) * 1.08) * (t ** 1.15) + (0.24 * p if t > 0.72 else 0.0))
            col = _mix(base, warm, k)
            for x in range(W):
                px[x, y] = col
        sy = int(round(14.0 - 6.0 * p))
        _draw_sunrise_sun(px, 32, sy, p, anim_phase=anim_phase, ring=ring, with_rays=True)
        for y in range(13, 16):
            for x in range(W):
                wave = 0.65 + 0.35 * math.sin(x * 0.24 - ang + (y - 13) * 1.1)
                boost = p * wave * (0.85 + 0.15 * shimmer)
                c = px[x, y]
                px[x, y] = (
                    min(255, int(c[0] + 115 * boost)),
                    min(255, int(c[1] + 68 * boost)),
                    min(255, int(c[2] + 22 * boost)),
                )
    elif variant == "sun_digits":
        breath = 0.5 + 0.5 * math.sin(ang)
        for y in range(H):
            t = y / (H - 1)
            night = _mix((6, 7, 22), (24, 15, 50), t)
            warm = _mix((92, 24, 76), (255, 140, 52), t)
            k = min(1.0, max(0.0, (p - 0.06) * 1.04) * (0.32 + 0.68 * t) * (0.93 + 0.07 * breath))
            col = _mix(night, warm, k)
            for x in range(W):
                px[x, y] = col
        # Crisp 4-way symmetric sun centered at x=51 (clear of HH:MM at x=3..35 and right edge x=63)
        cy = int(round(14.0 - 6.0 * p))
        _draw_sunrise_sun(px, 51, cy, p, anim_phase=anim_phase, ring=ring, with_rays=True)
        if ring:
            dcol = _mix((255, 200, 85), (255, 250, 210), breath)
            colon_k = 0.45 + 0.55 * breath
        else:
            dcol = _mix((130, 78, 38), (255, 224, 125), p)
            colon_k = 0.42 + 0.58 * breath
        _draw_alarm_digits(im, time_text, dcol, colon_k=colon_k, x0=3)
    elif variant == "waves":
        for y in range(H):
            t = y / (H - 1)
            sky = _mix(
                _mix((5, 7, 24), (30, 14, 52), t),
                _mix((120, 40, 90), (255, 150, 70), t),
                min(1.0, max(0.0, (p - 0.10)) * 0.98 * (0.4 + 0.6 * t)),
            )
            for x in range(W):
                px[x, y] = sky
        cy = int(round(13.0 - 6.0 * p))
        _draw_sunrise_sun(px, 46, cy, p, anim_phase=anim_phase, ring=ring, with_rays=(p >= 0.45 or ring))
        # Seamless rolling ocean waves (integer harmonic speeds 1, -1, 2 over 0..2pi loop)
        for layer, (base, amp, harmonic, col_d, col_l) in enumerate((
            (10.2, 1.25, 1, (10, 30, 70), (36, 102, 155)),
            (12.1, 1.10, -1, (14, 24, 58), (160, 66, 96)),
            (13.9, 0.85, 2, (8, 14, 40), (255, 148, 64)),
        )):
            for x in range(W):
                yy = base + amp * math.sin(x * 0.26 + ang * harmonic + layer * 1.4)
                iy = int(round(yy))
                for y in range(max(0, iy), H):
                    k = min(1.0, 0.18 + 0.82 * p)
                    glint = 0.22 * p if (y == iy and abs(x - 46) <= 7 and ((x + int(anim_phase * 20)) % 3 == 0)) else 0.0
                    c = _mix(col_d, col_l, min(1.0, (k if y == iy else k * 0.55) + glint))
                    px[x, y] = _mix(px[x, y], c, 0.80 if layer < 2 else 0.65)
    else:  # stars -> dawn
        rnd = random.Random(7)
        for y in range(H):
            t = y / (H - 1)
            night = _mix((4, 6, 22), (16, 18, 50), t)
            dawn = _mix((40, 20, 80), (255, 124, 60), t)
            k = max(0.0, (p - 0.22) / 0.78)
            col = _mix(night, dawn, min(1.0, k * (0.35 + 0.65 * t)))
            for x in range(W):
                px[x, y] = col
        stars = [(rnd.randrange(W), rnd.randrange(0, 10), rnd.random()) for _ in range(20)]
        if p < 0.85:
            fade = max(0.0, 1.0 - p * 1.18)
            for idx, (sx, sy, ph0) in enumerate(stars):
                if (sx + sy) % 2 == 0:
                    twk = 0.35 + 0.65 * (0.5 + 0.5 * math.sin(ang + idx * 1.3 + ph0 * 6.0))
                    px[sx, sy] = _mix(px[sx, sy], (225, 235, 255), fade * twk)
        if p < 0.68:
            mf = max(0.0, (0.68 - p) / 0.68)
            for y in range(8):
                for x in range(7):
                    if (x - 3) ** 2 + (y - 3) ** 2 <= 3.3 ** 2 and (x - 4.5) ** 2 + (y - 2.3) ** 2 > 2.7 ** 2:
                        px[56 + x, 1 + y] = _mix(px[56 + x, 1 + y], (220, 228, 255), mf)
        if p > 0.28 or ring:
            q = 1.0 if ring else (p - 0.28) / 0.72
            cy = int(round(14.0 - 6.0 * q))
            _draw_sunrise_sun(px, 30, cy, q, anim_phase=anim_phase, ring=ring, with_rays=True)
    return im


def build_alarm_loop_media(
    variant: str,
    p: float,
    time_text: str = "07:00",
    ring: bool = False,
) -> dict:
    """Seamless 20-frame animated GIF + sprite for physical panel & web preview."""
    if variant not in ALARM_ANIM_IDS:
        variant = "sun_digits"
    n = ALARM_LOOP_FRAMES
    iv = ALARM_FRAME_MS
    frames = [
        alarm_frame(variant, p, time_text=time_text, anim_phase=(i / float(n)), ring=ring)
        for i in range(n)
    ]
    gif = _encode_gif(frames, iv, n_colors=32)
    if len(gif) > 25500:
        gif = _encode_gif(frames, iv, n_colors=16)
    return {
        "gif": gif,
        "sprite": _sprite_png(frames),
        "frames": len(frames),
        "interval_ms": iv,
        "variant": variant,
    }


def alarm_media(variant: str, time_text: str, sunrise_min: int, target_brightness: int) -> dict:
    """Return 4 preview phases + final ring frame."""
    if variant not in ALARM_ANIM_IDS:
        variant = "sun_digits"
    phases = [0.05, 0.35, 0.7, 1.0]
    frames = [alarm_frame(variant, p, time_text) for p in phases]
    return {"phases": frames, "final": frames[-1], "variant": variant,
            "sunrise_min": sunrise_min, "brightness": target_brightness}


# =========================================================================== playlist

PLAYLIST_FILE = DATA_DIR / "playlist.json"
PLAYLIST_STEP_TYPES = [
    {"id": "clock", "name": "Часы"},
    {"id": "text", "name": "Текст"},
    {"id": "weather", "name": "Погода"},
    {"id": "astro", "name": "Астрономия"},
    {"id": "eco", "name": "Экология"},
    {"id": "sensors", "name": "Датчики дома"},
    {"id": "events", "name": "События"},
    {"id": "finance", "name": "Финансы"},
    {"id": "scene", "name": "Сцена"},
    {"id": "preset", "name": "Статус"},
    {"id": "pixels", "name": "Рисунок"},
]
PLAYLIST_NO_DURATION_TYPES = ("events", "sensors", "finance")
PLAYLIST_DEFAULT = {"active": False, "current": 0, "step_started_at": 0, "steps": [], "resume": None,
                    "last_attempt": 0}


def load_playlist() -> dict:
    st = _state_load(PLAYLIST_FILE, PLAYLIST_DEFAULT)
    steps = []
    for s in st.get("steps") if isinstance(st.get("steps"), list) else []:
        if not isinstance(s, dict):
            continue
        typ = s.get("type")
        if typ not in [t["id"] for t in PLAYLIST_STEP_TYPES]:
            continue
        step = {"type": typ}
        if typ not in PLAYLIST_NO_DURATION_TYPES:
            try:
                dur = max(0, min(3600, int(s.get("duration", 10))))
            except (TypeError, ValueError):
                dur = 10
            step["duration"] = dur
        # events/sensors/finance steps have no duration: their own FSM signals when the
        # current event/card has played its full screen cycle. Legacy durations are
        # ignored/dropped and keep working until the next save migrates them out.
        if typ == "text":
            step["text"] = str(s.get("text") or "").strip()[:600]
            if s.get("color"):
                step["color"] = str(s.get("color") or "").strip().lstrip("#")[:6]
            if s.get("speed") is not None:
                try:
                    step["speed"] = max(0, min(100, int(s.get("speed"))))
                except (TypeError, ValueError):
                    pass
            if "rainbow" in s:
                step["rainbow"] = bool(s.get("rainbow"))
            if s.get("effect"):
                step["effect"] = str(s.get("effect"))
        if typ == "scene":
            step["id"] = str(s.get("id") or "storm")
        if typ == "preset":
            step["id"] = s.get("id") if s.get("id") in ("busy", "call", "free") else "busy"
        if typ == "pixels":
            step["id"] = str(s.get("id") or "")
        steps.append(step)
    st["steps"] = steps
    st["active"] = bool(st.get("active", False))
    try:
        st["current"] = max(0, int(st.get("current", 0)))
    except (TypeError, ValueError):
        st["current"] = 0
    return st


def save_playlist(st: dict) -> None:
    _state_save(PLAYLIST_FILE, st)


# =========================================================================== pixel art gallery

PIXEL_GALLERY_FILE = DATA_DIR / "pixel_gallery.json"


def _clean_pixels_map(raw_px) -> dict[str, str]:
    out: dict[str, str] = {}
    if not isinstance(raw_px, dict):
        return out
    for k, v in raw_px.items():
        if not isinstance(k, str) or "," not in k:
            continue
        parts = k.split(",", 1)
        try:
            x, y = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        if not (0 <= x < W and 0 <= y < H):
            continue
        col = str(v or "").strip().lstrip("#").lower()
        if len(col) == 3:
            col = "".join(c * 2 for c in col)
        if len(col) == 6 and all(c in "0123456789abcdef" for c in col):
            out[f"{x},{y}"] = "#" + col
    return out


def load_pixel_gallery() -> dict:
    st = _state_load(PIXEL_GALLERY_FILE, {"items": []})
    items = []
    for i, it in enumerate(st.get("items") if isinstance(st.get("items"), list) else []):
        if not isinstance(it, dict):
            continue
        px = _clean_pixels_map(it.get("pixels"))
        if not px:
            continue
        nm = str(it.get("name") or "").strip()[:36] or f"Рисунок {i + 1}"
        items.append({
            "id": str(it.get("id") or f"px_{i + 1}"),
            "name": nm,
            "pixels": px,
            "count": len(px),
            "updated_at": float(it.get("updated_at") or 0.0),
        })
    return {"items": items}


def save_pixel_gallery(st: dict) -> None:
    _state_save(PIXEL_GALLERY_FILE, {"items": st.get("items") or []})
