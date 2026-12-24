"""Visible AI control overlay: monitor edge glow, task HUD card and cursor.

Every visual is rendered with Pillow at high resolution (3x/4x supersampling,
LANCZOS downsampling, true per-pixel alpha) and shown through Win32 layered
windows (WS_EX_LAYERED + UpdateLayeredWindow) that are topmost, never activated
and excluded from screen capture (WDA_EXCLUDEFROMCAPTURE). The edge glow is a
thin luminous frame around every monitor, click-through and never focused. The
HUD is a compact card with Pause / Close-access buttons, draggable with its
position saved. WINFRAME_OVERLAY_CAPTURE=1 disables the capture exclusion for
local visual debugging only.

The Win32 message loop runs on its own daemon thread; other threads only talk
to the cursor through a queue.
"""
from __future__ import annotations

import ctypes
import json
import math
import os
import queue
import threading
import time
from ctypes import wintypes
from pathlib import Path

# Must run before any window is created; a no-op when the host already did it.
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

import killswitch

ORANGE, GREY = "#F97316", "#8A8A8A"
IDLE_HIDE_S = 15.0
GLIDE_STEPS, GLIDE_MS = 8, 14
TICK_MS = 40
WDA_EXCLUDEFROMCAPTURE = 0x11
DEBUG_CAPTURE = os.environ.get("WINFRAME_OVERLAY_CAPTURE") == "1"

HUD_W = 400
HUD_MAX_TASKS = 6
HUD_ROW_H = 26
HUD_BTN_H = 34
HUD_PAD_X = 20
SHADOW_PAD = 20
CARD_RADIUS = 16
SS = 3
HUD_POLL_S = 0.18
HUD_STALE_S = 1800.0
ACTIVE_SHOW_S = 45.0
PAUSED_SHOW_S = 900.0
HUD_PATH = killswitch.STATE_DIR / "hud.json"
HUD_POS_PATH = killswitch.STATE_DIR / "hud-pos.json"
ACTIVITY_PATH = killswitch.STATE_DIR / "activity.json"
VOICE_PATH = killswitch.STATE_DIR / "voice.json"
CURSOR_REQUEST_PATH = killswitch.STATE_DIR / "cursor.json"
VOICE_STALE_S = 180.0

# Palette — dark navy card, warm orange accent, amber/grey when paused.
TEXT = (241, 245, 249, 255)
MUTED = (148, 163, 184, 255)
DIM = (104, 120, 145, 255)
PENDING = (126, 142, 166, 255)
ACCENT = (249, 115, 22, 255)
ACCENT_SOFT = (251, 146, 60, 255)
SUCCESS = (52, 211, 153, 255)
PAUSED_ACCENT = (245, 158, 11, 255)
PAUSED_SOFT = (253, 216, 138, 255)
TARGET = (143, 180, 224, 255)
VOICE = (134, 239, 172, 255)
HAIRLINE = (32, 46, 68, 255)
BORDER = (42, 60, 88, 255)
ROW_ACTIVE = (22, 36, 60, 255)
ROW_PAUSED = (42, 34, 20, 255)
BADGE_OK = ((14, 48, 38, 255), (31, 94, 72, 255), (110, 231, 183, 255))
BADGE_PAUSE = ((60, 44, 18, 255), (126, 90, 30, 255), PAUSED_SOFT)

BTN_PAUSE = {
    "normal": ((249, 115, 22, 255), (251, 146, 60, 255), (26, 18, 6, 255)),
    "hover": ((251, 138, 53, 255), (253, 186, 116, 255), (26, 18, 6, 255)),
    "pressed": ((225, 101, 12, 255), (249, 115, 22, 255), (26, 18, 6, 255)),
}
BTN_RESUME = {
    "normal": ((34, 197, 94, 255), (74, 222, 128, 255), (5, 46, 22, 255)),
    "hover": ((52, 211, 153, 255), (134, 239, 172, 255), (5, 46, 22, 255)),
    "pressed": ((22, 163, 74, 255), (34, 197, 94, 255), (5, 46, 22, 255)),
}
BTN_CLOSE = {
    "normal": ((26, 21, 34, 255), (76, 42, 52, 255), (243, 176, 183, 255)),
    "hover": ((40, 26, 38, 255), (122, 59, 71, 255), (251, 213, 217, 255)),
    "pressed": ((18, 14, 26, 255), (58, 32, 41, 255), (233, 160, 168, 255)),
}
BTN_MIC_ON = {
    "normal": ((16, 42, 46, 255), (32, 100, 96, 255), (134, 239, 172, 255)),
    "hover": ((22, 58, 62, 255), (52, 140, 130, 255), (190, 247, 214, 255)),
    "pressed": ((12, 34, 38, 255), (24, 80, 78, 255), (110, 231, 183, 255)),
}
BTN_MIC_MUTED = {
    "normal": ((44, 30, 28, 255), (120, 72, 56, 255), (253, 200, 150, 255)),
    "hover": ((58, 38, 32, 255), (158, 92, 68, 255), (254, 215, 170, 255)),
    "pressed": ((34, 22, 20, 255), (96, 56, 44, 255), (245, 180, 130, 255)),
}
BTN_INTERRUPT = {
    "normal": ((40, 28, 30, 255), (112, 62, 70, 255), (251, 190, 196, 255)),
    "hover": ((56, 36, 38, 255), (152, 82, 92, 255), (254, 215, 219, 255)),
    "pressed": ((30, 20, 22, 255), (90, 48, 56, 255), (240, 165, 172, 255)),
}
BTN_RATE = {
    "normal": ((22, 36, 60, 255), (52, 78, 112, 255), (214, 226, 244, 255)),
    "hover": ((30, 48, 78, 255), (80, 112, 156, 255), (238, 245, 255, 255)),
    "pressed": ((16, 28, 48, 255), (40, 62, 94, 255), (188, 204, 224, 255)),
}

FONT_DIR = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
_FONT_CACHE: dict[tuple[str, int], ImageFont.FreeTypeFont] = {}


def _font(name: str, px: float) -> ImageFont.FreeTypeFont:
    """Load a cached Segoe UI face from the Windows font directory."""
    size = max(6, int(round(px)))
    key = (name, size)
    font = _FONT_CACHE.get(key)
    if font is None:
        path = FONT_DIR / name
        try:
            font = ImageFont.truetype(str(path), size)
        except OSError:
            font = ImageFont.load_default(size=size)
        _FONT_CACHE[key] = font
    return font


def _ellipsize(draw: ImageDraw.ImageDraw, text: str, font, max_w: float) -> str:
    """Trim text to max_w pixels (measured in the supplied font) with an ellipsis."""
    if draw.textlength(text, font=font) <= max_w:
        return text
    ell = "…"
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if draw.textlength(text[:mid].rstrip() + ell, font=font) <= max_w:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo].rstrip() + ell


def _polyline(draw: ImageDraw.ImageDraw, pts, fill, width: int) -> None:
    """Draw a thick polyline with rounded joins and round caps (in device px)."""
    draw.line(pts, fill=fill, width=width, joint="curve")
    r = width / 2.0
    for px, py in (pts[0], pts[-1]):
        draw.ellipse([px - r, py - r, px + r, py + r], fill=fill)


def _render_hud_image(title: str, target: str, tasks: list[str], active: int,
                      extra: int, paused: bool, hover: str | None,
                      press: str | None, voice_line: str = "",
                      mic_muted: bool = False, tts_rate: int = 0):
    """Render the HUD window image (card + soft shadow) at supersampled quality.

    Returns (window_rgba_image, buttons, card_height). Button rectangles are in
    card coordinates (shadow padding excluded).
    """
    rows = len(tasks) + (1 if extra > 0 else 0)

    # ---- 1x layout (all coordinates below are logical pixels) ----
    y = 17
    title_cy = y + 9
    y += 20
    target_cy = None
    if target:
        target_cy = y + 7
        y += 16
    voice_cy = None
    if voice_line and not paused:
        voice_cy = y + 7
        y += 16
    y += 7
    sep_y = y
    y += 10
    section_cy = None
    if rows:
        section_cy = y + 7
        y += 18
        tasks_top = y
        y += rows * HUD_ROW_H
        y += 8
    btn_y = y
    y += HUD_BTN_H
    mic_y = y + 8
    y = mic_y + HUD_BTN_H
    int_y = y + 8
    y = int_y + HUD_BTN_H
    rate_y = y + 8
    y = rate_y + HUD_BTN_H
    y += 10
    footer_cy = y + 4
    footer_cy2 = y + 16
    footer_cy3 = y + 28
    card_h = y + 41

    S = SS
    w_ss, h_ss = HUD_W * S, card_h * S
    card = Image.new("RGBA", (w_ss, h_ss), (0, 0, 0, 0))

    # vertical navy gradient clipped to the rounded card shape
    top_c, bot_c = (16, 28, 48), (8, 15, 27)
    grad = Image.new("RGB", (1, h_ss))
    grad.putdata([
        (
            int(top_c[0] + (bot_c[0] - top_c[0]) * row / max(1, h_ss - 1)),
            int(top_c[1] + (bot_c[1] - top_c[1]) * row / max(1, h_ss - 1)),
            int(top_c[2] + (bot_c[2] - top_c[2]) * row / max(1, h_ss - 1)),
        )
        for row in range(h_ss)
    ])
    grad = grad.resize((w_ss, h_ss))
    mask = Image.new("L", (w_ss, h_ss), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        [0, 0, w_ss - 1, h_ss - 1], radius=CARD_RADIUS * S, fill=255)
    card.paste(grad, (0, 0), mask)

    draw = ImageDraw.Draw(card)

    # 1px border + subtle inner top-light bevel
    draw.rounded_rectangle(
        [0.5 * S, 0.5 * S, w_ss - 1 - 0.5 * S, h_ss - 1 - 0.5 * S],
        radius=CARD_RADIUS * S, outline=BORDER, width=S)
    draw.rounded_rectangle(
        [1.4 * S, 1.4 * S, w_ss - 1 - 1.4 * S, h_ss - 1 - 1.4 * S],
        radius=(CARD_RADIUS - 1.4) * S, outline=(255, 255, 255, 16), width=S)

    title_font = _font("seguisb.ttf", 15 * S)
    target_font = _font("segoeui.ttf", 12 * S)
    voice_font = _font("seguisb.ttf", 12 * S)
    section_font = _font("seguisb.ttf", 10 * S)
    body_font = _font("segoeui.ttf", 13 * S)
    body_semi = _font("seguisb.ttf", 13 * S)
    extra_font = _font("segoeui.ttf", 12 * S)
    btn_font = _font("segoeuib.ttf", 13 * S)
    badge_font = _font("segoeuib.ttf", 9.5 * S)
    footer_font = _font("segoeui.ttf", 10.5 * S)

    # ---- header: status dot, title, state pill ----
    dot_colour = PAUSED_ACCENT if paused else SUCCESS
    halo = (245, 158, 11, 42) if paused else (52, 211, 153, 42)
    dx = HUD_PAD_X + 5
    draw.ellipse([(dx - 8) * S, (title_cy - 8) * S, (dx + 8) * S, (title_cy + 8) * S],
                 fill=halo)
    draw.ellipse([(dx - 4.2) * S, (title_cy - 4.2) * S,
                  (dx + 4.2) * S, (title_cy + 4.2) * S], fill=dot_colour)

    badge_text = "ПАУЗА" if paused else "РАБОТАЕТ"
    badge_bg, badge_edge, badge_fg = BADGE_PAUSE if paused else BADGE_OK
    badge_tw = draw.textlength(badge_text, font=badge_font) / S
    badge_w = badge_tw + 22
    bx2 = HUD_W - HUD_PAD_X
    bx1 = bx2 - badge_w
    draw.rounded_rectangle(
        [bx1 * S, (title_cy - 10) * S, bx2 * S, (title_cy + 10) * S],
        radius=10 * S, fill=badge_bg, outline=badge_edge, width=S)
    draw.text(((bx1 + bx2) / 2 * S, (title_cy + 0.4) * S), badge_text,
              font=badge_font, fill=badge_fg, anchor="mm")

    title_x = 40
    title_text = _ellipsize(draw, title, title_font, (bx1 - 10 - title_x) * S)
    draw.text((title_x * S, (title_cy + 0.5) * S), title_text,
              font=title_font, fill=TEXT, anchor="lm")

    if target and target_cy is not None:
        # small vector monitor glyph
        ic = (132, 170, 214, 255)
        lw = max(1, round(1.3 * S))
        draw.rounded_rectangle(
            [21 * S, (target_cy - 5) * S, 32 * S, (target_cy + 4) * S],
            radius=2 * S, outline=ic, width=lw)
        draw.line([(24 * S, (target_cy + 7) * S), (29 * S, (target_cy + 7) * S)],
                  fill=ic, width=lw)
        draw.line([(26.5 * S, (target_cy + 4) * S), (26.5 * S, (target_cy + 7) * S)],
                  fill=ic, width=lw)
        target_text = _ellipsize(draw, target, target_font,
                                 (HUD_W - 42 - HUD_PAD_X) * S)
        draw.text((42 * S, (target_cy + 0.5) * S), target_text,
                  font=target_font, fill=TARGET, anchor="lm")

    if voice_cy is not None and voice_line:
        vc = VOICE
        draw.rounded_rectangle(
            [23.5 * S, (voice_cy - 5.5) * S, 28.5 * S, (voice_cy + 1.5) * S],
            radius=2.5 * S, fill=vc)
        draw.arc(
            [21.2 * S, (voice_cy - 1.8) * S, 31.0 * S, (voice_cy + 5.2) * S],
            0, 180, fill=vc, width=max(1, round(1.4 * S)))
        draw.line(
            [(26.1 * S, (voice_cy + 5.0) * S), (26.1 * S, (voice_cy + 8.2) * S)],
            fill=vc, width=max(1, round(1.4 * S)))
        draw.line(
            [(22.8 * S, (voice_cy + 8.2) * S), (29.4 * S, (voice_cy + 8.2) * S)],
            fill=vc, width=max(1, round(1.4 * S)))
        voice_text = _ellipsize(
            draw, voice_line, voice_font, (HUD_W - 44 - HUD_PAD_X) * S)
        draw.text((44 * S, (voice_cy + 0.5) * S), voice_text,
                  font=voice_font, fill=vc, anchor="lm")

    draw.line([(HUD_PAD_X * S, sep_y * S), ((HUD_W - HUD_PAD_X) * S, sep_y * S)],
              fill=HAIRLINE, width=S)

    # ---- task section ----
    if rows and section_cy is not None:
        draw.text(((HUD_PAD_X + 2) * S, section_cy * S), "ЗАДАЧИ",
                  font=section_font, fill=DIM, anchor="lm")
        if tasks:
            if active >= len(tasks):
                progress, prog_colour = "ГОТОВО", SUCCESS
            elif active < 0:
                progress, prog_colour = "ОЖИДАНИЕ", MUTED
            elif paused:
                progress = f"ПАУЗА · ШАГ {active + 1}/{len(tasks)}"
                prog_colour = PAUSED_SOFT
            else:
                progress = f"ШАГ {active + 1} ИЗ {len(tasks)}"
                prog_colour = MUTED
            draw.text(((HUD_W - HUD_PAD_X - 2) * S, section_cy * S), progress,
                      font=section_font, fill=prog_colour, anchor="rm")

        ty = tasks_top
        for idx, task in enumerate(tasks):
            if active < 0:
                state = "pending"
            elif active >= len(tasks) or idx < active:
                state = "done"
            elif idx == active:
                state = "current"
            else:
                state = "pending"
            cy = ty + HUD_ROW_H / 2
            cx = 30.0
            if state == "current":
                state_accent = PAUSED_ACCENT if paused else ACCENT
                draw.rounded_rectangle(
                    [12 * S, (ty + 1.5) * S, (HUD_W - 12) * S,
                     (ty + HUD_ROW_H - 1.5) * S],
                    radius=8 * S, fill=ROW_PAUSED if paused else ROW_ACTIVE)
                draw.rounded_rectangle(
                    [12 * S, (ty + 7) * S, 15 * S, (ty + HUD_ROW_H - 7) * S],
                    radius=1.5 * S, fill=state_accent)
                draw.ellipse(
                    [(cx - 8) * S, (cy - 8) * S, (cx + 8) * S, (cy + 8) * S],
                    outline=state_accent, width=round(2 * S))
                if paused:
                    draw.rounded_rectangle(
                        [(cx - 4.2) * S, (cy - 4.0) * S, (cx - 1.6) * S, (cy + 4.0) * S],
                        radius=1.2 * S, fill=state_accent)
                    draw.rounded_rectangle(
                        [(cx + 1.6) * S, (cy - 4.0) * S, (cx + 4.2) * S, (cy + 4.0) * S],
                        radius=1.2 * S, fill=state_accent)
                else:
                    draw.polygon(
                        [(cx - 2.6) * S, (cy - 4.4) * S, (cx - 2.6) * S, (cy + 4.4) * S,
                         (cx + 4.8) * S, (cy + 0.2) * S], fill=state_accent)
                colour, font = TEXT, body_semi
            elif state == "done":
                draw.ellipse(
                    [(cx - 8) * S, (cy - 8) * S, (cx + 8) * S, (cy + 8) * S],
                    fill=(20, 66, 50, 255))
                _polyline(draw, [
                    ((cx - 3.4) * S, (cy + 0.2) * S),
                    ((cx - 1.1) * S, (cy + 2.7) * S),
                    ((cx + 3.9) * S, (cy - 2.9) * S),
                ], SUCCESS, round(2.0 * S))
                colour, font = MUTED, body_font
            else:
                draw.ellipse(
                    [(cx - 7.2) * S, (cy - 7.2) * S, (cx + 7.2) * S, (cy + 7.2) * S],
                    outline=(64, 80, 105, 255), width=round(1.5 * S))
                colour, font = PENDING, body_font
            row_font = font
            row_text = _ellipsize(draw, task, row_font, (HUD_W - 48 - 18) * S)
            draw.text((48 * S, (cy + 0.5) * S), row_text, font=row_font,
                      fill=colour, anchor="lm")
            ty += HUD_ROW_H

        if extra > 0:
            draw.text((48 * S, (ty + HUD_ROW_H / 2 + 0.5) * S), f"+ ещё {extra}",
                      font=extra_font, fill=DIM, anchor="lm")

    # ---- action buttons ----
    gap = 10
    btn_w = (HUD_W - 2 * HUD_PAD_X - gap) // 2
    px1 = HUD_PAD_X
    cx1 = px1 + btn_w + gap

    def btn_state(action: str) -> str:
        if press == action and hover == action:
            return "pressed"
        if press is not None:
            return "normal"
        if hover == action:
            return "hover"
        return "normal"

    def draw_button(x1: int, label: str, palette: dict, icon: str,
                    state: str, width: int | None = None, y1: int | None = None) -> None:
        bg, edge, fg = palette[state]
        width = btn_w if width is None else width
        y1 = btn_y if y1 is None else y1
        y2 = y1 + HUD_BTN_H
        draw.rounded_rectangle(
            [x1 * S, y1 * S, (x1 + width) * S, y2 * S],
            radius=9 * S, fill=bg, outline=edge, width=S)
        if state != "pressed" and icon in ("pause", "play"):
            draw.rounded_rectangle(
                [(x1 + 1.2) * S, (y1 + 1.2) * S,
                 (x1 + width - 1.2) * S, (y2 - 1.2) * S],
                radius=8 * S, outline=(255, 255, 255, 34), width=max(1, S // 2))
        tw = draw.textlength(label, font=btn_font) / S
        total = 10 + 7 + tw
        gx = x1 + (width - total) / 2
        cy = (y1 + y2) / 2
        if icon == "pause":
            draw.rounded_rectangle(
                [gx * S, (cy - 4.2) * S, (gx + 2.9) * S, (cy + 4.2) * S],
                radius=0.9 * S, fill=fg)
            draw.rounded_rectangle(
                [(gx + 6.1) * S, (cy - 4.2) * S, (gx + 9.0) * S, (cy + 4.2) * S],
                radius=0.9 * S, fill=fg)
        elif icon == "play":
            draw.polygon(
                [(gx + 1.0) * S, (cy - 4.7) * S, (gx + 1.0) * S, (cy + 4.7) * S,
                 (gx + 9.0) * S, cy * S], fill=fg)
        elif icon == "stop":
            draw.rounded_rectangle(
                [(gx + 1.3) * S, (cy - 3.8) * S, (gx + 8.7) * S, (cy + 3.8) * S],
                radius=1.6 * S, fill=fg)
        elif icon == "minus":
            draw.rounded_rectangle(
                [(gx + 0.8) * S, (cy - 1.1) * S, (gx + 8.2) * S, (cy + 1.1) * S],
                radius=1.1 * S, fill=fg)
        elif icon == "plus":
            draw.rounded_rectangle(
                [(gx + 0.8) * S, (cy - 1.1) * S, (gx + 8.2) * S, (cy + 1.1) * S],
                radius=1.1 * S, fill=fg)
            draw.rounded_rectangle(
                [(gx + 3.4) * S, (cy - 3.7) * S, (gx + 5.6) * S, (cy + 3.7) * S],
                radius=1.1 * S, fill=fg)
        elif icon in ("mic", "mic_off"):
            lw = max(1, round(1.3 * S))
            draw.rounded_rectangle(
                [(gx + 2.3) * S, (cy - 4.8) * S, (gx + 6.7) * S, (cy + 0.9) * S],
                radius=2.2 * S, fill=fg)
            draw.arc(
                [(gx + 0.5) * S, (cy - 1.7) * S, (gx + 8.5) * S, (cy + 4.9) * S],
                0, 180, fill=fg, width=lw)
            draw.line(
                [(gx + 4.5) * S, (cy + 4.7) * S, (gx + 4.5) * S, (cy + 7.0) * S],
                fill=fg, width=lw)
            draw.line(
                [(gx + 2.2) * S, (cy + 7.0) * S, (gx + 6.8) * S, (cy + 7.0) * S],
                fill=fg, width=lw)
            if icon == "mic_off":
                _polyline(draw, [((gx + 0.2) * S, (cy + 7.2) * S),
                                 ((gx + 8.8) * S, (cy - 5.2) * S)],
                          fg, round(1.8 * S))
        else:
            lw = round(2.0 * S)
            _polyline(draw, [((gx + 1.0) * S, (cy - 3.9) * S),
                             ((gx + 8.4) * S, (cy + 3.9) * S)], fg, lw)
            _polyline(draw, [((gx + 8.4) * S, (cy - 3.9) * S),
                             ((gx + 1.0) * S, (cy + 3.9) * S)], fg, lw)
        draw.text(((gx + 17) * S, (cy + 0.5) * S), label, font=btn_font,
                  fill=fg, anchor="lm")

    draw_button(px1, "Продолжить" if paused else "Пауза",
                BTN_RESUME if paused else BTN_PAUSE,
                "play" if paused else "pause", btn_state("pause"))
    draw_button(cx1, "Закрыть доступ", BTN_CLOSE, "close", btn_state("close"))
    full_w = HUD_W - 2 * HUD_PAD_X
    draw_button(px1, "Включить микрофон" if mic_muted else "Выключить микрофон",
                BTN_MIC_MUTED if mic_muted else BTN_MIC_ON,
                "mic_off" if mic_muted else "mic", btn_state("mic"),
                width=full_w, y1=mic_y)
    draw_button(px1, "Прервать речь", BTN_INTERRUPT, "stop",
                btn_state("interrupt"), width=full_w, y1=int_y)
    draw_button(px1, "Медленнее", BTN_RATE, "minus", btn_state("slower"), y1=rate_y)
    draw_button(cx1, "Быстрее", BTN_RATE, "plus", btn_state("faster"), y1=rate_y)
    buttons = [
        (px1, btn_y, px1 + btn_w, btn_y + HUD_BTN_H, "pause"),
        (cx1, btn_y, cx1 + btn_w, btn_y + HUD_BTN_H, "close"),
        (px1, mic_y, px1 + full_w, mic_y + HUD_BTN_H, "mic"),
        (px1, int_y, px1 + full_w, int_y + HUD_BTN_H, "interrupt"),
        (px1, rate_y, px1 + btn_w, rate_y + HUD_BTN_H, "slower"),
        (cx1, rate_y, cx1 + btn_w, rate_y + HUD_BTN_H, "faster"),
    ]

    # ---- footer hotkeys hint ----
    hint1 = _ellipsize(
        draw,
        "Ctrl+Alt+K — пауза/продолжить · Ctrl+Alt+Q — закрыть доступ",
        footer_font, (HUD_W - 28) * S)
    draw.text(((HUD_W / 2) * S, (footer_cy + 0.5) * S), hint1,
              font=footer_font, fill=DIM, anchor="mm")
    hint2 = _ellipsize(
        draw,
        "Ctrl+Alt+M — микрофон · Ctrl+Alt+S — прервать речь",
        footer_font, (HUD_W - 28) * S)
    draw.text(((HUD_W / 2) * S, (footer_cy2 + 0.5) * S), hint2,
              font=footer_font, fill=DIM, anchor="mm")
    rate_value = max(-10, min(10, int(tts_rate)))
    if rate_value == 0:
        rate_text = "Скорость речи: 0 (обычная)"
    else:
        strength = "очень " if abs(rate_value) >= 6 else ""
        direction = "быстрее" if rate_value > 0 else "медленнее"
        rate_text = f"Скорость речи: {rate_value:+d} ({strength}{direction})"
    hint3 = _ellipsize(draw, rate_text, footer_font, (HUD_W - 28) * S)
    draw.text(((HUD_W / 2) * S, (footer_cy3 + 0.5) * S), hint3,
              font=footer_font, fill=TARGET, anchor="mm")

    # downsample card to 1x with LANCZOS
    card_1x = card.resize((HUD_W, card_h), Image.Resampling.LANCZOS)

    # soft true-alpha shadow, built at 1x (the blur already gives smooth alpha)
    win_w, win_h = HUD_W + 2 * SHADOW_PAD, card_h + 2 * SHADOW_PAD
    shadow = Image.new("RGBA", (win_w, win_h), (0, 0, 0, 0))
    sd = ImageDraw.Draw(shadow)
    sd.rounded_rectangle(
        [SHADOW_PAD + 2, SHADOW_PAD + 6, SHADOW_PAD + HUD_W - 2,
         SHADOW_PAD + card_h - 1],
        radius=CARD_RADIUS - 2, fill=(0, 0, 0, 105))
    shadow = shadow.filter(ImageFilter.GaussianBlur(9))
    tight = Image.new("RGBA", (win_w, win_h), (0, 0, 0, 0))
    ImageDraw.Draw(tight).rounded_rectangle(
        [SHADOW_PAD + 1, SHADOW_PAD + 2, SHADOW_PAD + HUD_W - 1,
         SHADOW_PAD + card_h],
        radius=CARD_RADIUS, fill=(0, 0, 0, 60))
    tight = tight.filter(ImageFilter.GaussianBlur(3))
    out = Image.new("RGBA", (win_w, win_h), (0, 0, 0, 0))
    out.alpha_composite(shadow)
    out.alpha_composite(tight)
    out.alpha_composite(card_1x, (SHADOW_PAD, SHADOW_PAD))
    return out, buttons, card_h


# ============================================================================
# Win32 layered-window plumbing
# ============================================================================
class _BLENDFUNCTION(ctypes.Structure):
    _fields_ = [
        ("BlendOp", ctypes.c_ubyte),
        ("BlendFlags", ctypes.c_ubyte),
        ("SourceConstantAlpha", ctypes.c_ubyte),
        ("AlphaFormat", ctypes.c_ubyte),
    ]


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", _BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 1)]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
    ]


_MONITORENUMPROC = ctypes.WINFUNCTYPE(
    wintypes.BOOL, wintypes.HANDLE, wintypes.HDC,
    ctypes.POINTER(wintypes.RECT), wintypes.LPARAM)

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

_kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
_kernel32.GetModuleHandleW.restype = wintypes.HMODULE
_user32.CreateWindowExW.argtypes = [
    wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
]
_user32.CreateWindowExW.restype = wintypes.HWND
_user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
_user32.ShowWindow.restype = wintypes.BOOL
_user32.SetWindowPos.argtypes = [
    wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
    ctypes.c_int, ctypes.c_int, wintypes.UINT,
]
_user32.SetWindowPos.restype = wintypes.BOOL
_user32.UpdateLayeredWindow.argtypes = [
    wintypes.HWND, wintypes.HDC, ctypes.POINTER(wintypes.POINT),
    ctypes.POINTER(wintypes.SIZE), wintypes.HDC, ctypes.POINTER(wintypes.POINT),
    wintypes.DWORD, ctypes.POINTER(_BLENDFUNCTION), wintypes.DWORD,
]
_user32.UpdateLayeredWindow.restype = wintypes.BOOL
_user32.GetDC.argtypes = [wintypes.HWND]
_user32.GetDC.restype = wintypes.HDC
_user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
_user32.ReleaseDC.restype = ctypes.c_int
_user32.DestroyWindow.argtypes = [wintypes.HWND]
_user32.DestroyWindow.restype = wintypes.BOOL
_user32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
_user32.SetWindowDisplayAffinity.restype = wintypes.BOOL
_user32.EnumDisplayMonitors.argtypes = [
    wintypes.HDC, ctypes.POINTER(wintypes.RECT), _MONITORENUMPROC, wintypes.LPARAM]
_user32.EnumDisplayMonitors.restype = wintypes.BOOL
_user32.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_MONITORINFO)]
_user32.GetMonitorInfoW.restype = wintypes.BOOL
_user32.GetSystemMetrics.argtypes = [ctypes.c_int]
_user32.GetSystemMetrics.restype = ctypes.c_int
_user32.SetTimer.argtypes = [wintypes.HWND, ctypes.c_size_t, wintypes.UINT, ctypes.c_void_p]
_user32.SetTimer.restype = ctypes.c_size_t
_user32.KillTimer.argtypes = [wintypes.HWND, ctypes.c_size_t]
_user32.KillTimer.restype = wintypes.BOOL
_user32.SetCapture.argtypes = [wintypes.HWND]
_user32.SetCapture.restype = wintypes.HWND
_user32.ReleaseCapture.argtypes = []
_user32.ReleaseCapture.restype = wintypes.BOOL
_gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
_gdi32.CreateCompatibleDC.restype = wintypes.HDC
_gdi32.CreateDIBSection.argtypes = [
    wintypes.HDC, ctypes.POINTER(_BITMAPINFO), wintypes.UINT,
    ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD,
]
_gdi32.CreateDIBSection.restype = wintypes.HBITMAP
_gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
_gdi32.SelectObject.restype = wintypes.HGDIOBJ
_gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
_gdi32.DeleteObject.restype = wintypes.BOOL
_gdi32.DeleteDC.argtypes = [wintypes.HDC]
_gdi32.DeleteDC.restype = wintypes.BOOL

_WS_POPUP = 0x80000000
_WS_EX_LAYERED = 0x00080000
_WS_EX_TRANSPARENT = 0x00000020
_WS_EX_TOOLWINDOW = 0x00000080
_WS_EX_TOPMOST = 0x00000008
_WS_EX_NOACTIVATE = 0x08000000
_SW_HIDE = 0
_SW_SHOWNOACTIVATE = 4
_HWND_TOPMOST = wintypes.HWND(-1)
_SWP_NOACTIVATE = 0x0010
_SWP_SHOWWINDOW = 0x0040
_ULW_ALPHA = 2
_DIB_RGB_COLORS = 0
_AC_SRC_OVER = 0
_AC_SRC_ALPHA = 1
_TIMER_TICK = 1
_TIMER_GLIDE = 2


def _premul_bgra(img: Image.Image) -> bytes:
    """Convert straight-alpha RGBA pixels to premultiplied BGRA for ULW_ALPHA."""
    if img.mode != "RGBA":
        img = img.convert("RGBA")
    r, g, b, a = img.split()
    r = ImageChops.multiply(r, a)
    g = ImageChops.multiply(g, a)
    b = ImageChops.multiply(b, a)
    return Image.merge("RGBA", (b, g, r, a)).tobytes()


class _Dib:
    """Top-down 32-bit DIB section bound to a memory DC for UpdateLayeredWindow."""

    def __init__(self, w: int, h: int, screen_dc: int) -> None:
        self.w, self.h = w, h
        self.screen_dc = screen_dc
        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = 0
        self.bits = ctypes.c_void_p()
        self.memdc = _gdi32.CreateCompatibleDC(screen_dc)
        self.hbitmap = _gdi32.CreateDIBSection(
            screen_dc, ctypes.byref(bmi), _DIB_RGB_COLORS,
            ctypes.byref(self.bits), None, 0)
        if not self.memdc or not self.hbitmap or not self.bits.value:
            self.close()
            raise OSError("CreateDIBSection failed")
        _gdi32.SelectObject(self.memdc, self.hbitmap)

    def push(self, hwnd: int, x: int, y: int, premul: bytes,
             const_alpha: int = 255) -> bool:
        if len(premul) != self.w * self.h * 4:
            raise ValueError("pixel buffer size mismatch")
        ctypes.memmove(self.bits.value, premul, len(premul))
        pt_dst = wintypes.POINT(int(x), int(y))
        size = wintypes.SIZE(self.w, self.h)
        pt_src = wintypes.POINT(0, 0)
        blend = _BLENDFUNCTION(
            _AC_SRC_OVER, 0, max(0, min(255, int(const_alpha))), _AC_SRC_ALPHA)
        return bool(_user32.UpdateLayeredWindow(
            hwnd, self.screen_dc, ctypes.byref(pt_dst), ctypes.byref(size),
            self.memdc, ctypes.byref(pt_src), 0, ctypes.byref(blend), _ULW_ALPHA))

    def close(self) -> None:
        try:
            if getattr(self, "hbitmap", None):
                _gdi32.DeleteObject(self.hbitmap)
            if getattr(self, "memdc", None):
                _gdi32.DeleteDC(self.memdc)
        except Exception:
            pass
        self.hbitmap = None
        self.memdc = None


# ============================================================================
# Monitor edge glow
# ============================================================================
EDGE_T = 8
EDGE_PERIOD_ACTIVE = 2.8
EDGE_PERIOD_PAUSED = 4.8


def _edge_rgba(d: float, paused: bool):
    """Glowing frame profile by distance d (px) from the screen's outer edge."""
    core = math.exp(-((d / 0.8) ** 2))
    glow = math.exp(-((d / 2.3) ** 2))
    wide = math.exp(-((d / 3.8) ** 2))
    a = min(1.0, 0.55 * core + 0.50 * glow + 0.22 * wide) * 0.98
    t = min(1.0, d / 2.5)
    if paused:
        a *= 0.60
        r = 230 + (174 - 230) * t
        g = 216 + (164 - 216) * t
        b = 192 + (150 - 192) * t
    else:
        r = 255
        g = 212 + (120 - 212) * t
        b = 152 + (42 - 152) * t
    return int(round(r)), int(round(g)), int(round(b)), int(round(a * 255))


def _edge_strip_premul(w: int, h: int, kind: str, paused: bool) -> bytes:
    """Premultiplied BGRA pixels for one edge strip, gradient from the outer edge."""
    def pixel(d: float) -> bytes:
        r, g, b, a = _edge_rgba(d, paused)
        return bytes((b * a // 255, g * a // 255, r * a // 255, a))

    if kind == "top":
        return b"".join(pixel(y + 0.5) * w for y in range(h))
    if kind == "bottom":
        return b"".join(pixel(h - y - 0.5) * w for y in range(h))
    if kind == "left":
        row = b"".join(pixel(x + 0.5) for x in range(w))
    else:
        row = b"".join(pixel(w - x - 0.5) for x in range(w))
    return row * h


class _EdgeGlow:
    """Per-monitor glow strips: layered, click-through, topmost, capture-excluded."""

    def __init__(self, screen_dc: int, hinstance: int) -> None:
        self._screen_dc = screen_dc
        self._hinstance = hinstance
        self._windows: list[dict] = []
        self._layout: list[tuple[int, int, int, int]] = []
        self._visible = False
        self._paused: bool | None = None
        self._last_alpha = -1

    def _monitors(self) -> list[tuple[int, int, int, int]]:
        found: list[tuple[int, int, int, int]] = []

        @_MONITORENUMPROC
        def _collect(hmon, hdc, lprect, lparam):
            info = _MONITORINFO()
            info.cbSize = ctypes.sizeof(_MONITORINFO)
            if _user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
                r = info.rcMonitor
                w, h = r.right - r.left, r.bottom - r.top
                if w > 0 and h > 0:
                    found.append((r.left, r.top, w, h))
            return True

        try:
            _user32.EnumDisplayMonitors(None, None, _collect, 0)
        except Exception:
            found = []
        if not found:
            x = _user32.GetSystemMetrics(76)
            y = _user32.GetSystemMetrics(77)
            w = _user32.GetSystemMetrics(78)
            h = _user32.GetSystemMetrics(79)
            if w > 0 and h > 0:
                found.append((x, y, w, h))
        return found

    def _destroy_windows(self) -> None:
        for win in self._windows:
            try:
                _user32.DestroyWindow(win["hwnd"])
                win["dib"].close()
            except Exception:
                pass
        self._windows = []

    def _rebuild(self, monitors) -> None:
        self._destroy_windows()
        self._layout = list(monitors)
        try:
            for (mx, my, mw, mh) in monitors:
                t = EDGE_T
                if mw <= 2 * t or mh <= 2 * t:
                    continue
                strips = (
                    ("top", mx, my, mw, t),
                    ("bottom", mx, my + mh - t, mw, t),
                    ("left", mx, my, t, mh),
                    ("right", mx + mw - t, my, t, mh),
                )
                for kind, x, y, w, h in strips:
                    ex = (_WS_EX_LAYERED | _WS_EX_TRANSPARENT | _WS_EX_TOOLWINDOW
                          | _WS_EX_TOPMOST | _WS_EX_NOACTIVATE)
                    hwnd = _user32.CreateWindowExW(
                        ex, "STATIC", "WinFrame edge glow", _WS_POPUP,
                        x, y, w, h, None, None, self._hinstance, None)
                    if not hwnd:
                        continue
                    dib = _Dib(w, h, self._screen_dc)
                    self._windows.append({
                        "hwnd": hwnd, "x": x, "y": y, "w": w, "h": h,
                        "dib": dib,
                        "active": _edge_strip_premul(w, h, kind, False),
                        "paused": _edge_strip_premul(w, h, kind, True),
                        "shown": False, "affinity": False,
                        "profile": None,
                    })
        except Exception:
            self._destroy_windows()

    def _push(self, win: dict, paused: bool, alpha: int) -> None:
        key = "paused" if paused else "active"
        win["dib"].push(win["hwnd"], win["x"], win["y"], win[key], alpha)
        win["profile"] = key

    def _show_windows(self, paused: bool, alpha: int) -> None:
        for win in self._windows:
            self._push(win, paused, alpha)
            hwnd = win["hwnd"]
            _user32.ShowWindow(hwnd, _SW_SHOWNOACTIVATE)
            _user32.SetWindowPos(
                hwnd, _HWND_TOPMOST, win["x"], win["y"], win["w"], win["h"],
                _SWP_NOACTIVATE | _SWP_SHOWWINDOW)
            if not DEBUG_CAPTURE and not win["affinity"]:
                win["affinity"] = bool(_user32.SetWindowDisplayAffinity(
                    hwnd, WDA_EXCLUDEFROMCAPTURE))
            win["shown"] = True

    def hide(self) -> None:
        if self._visible:
            for win in self._windows:
                if win["shown"]:
                    _user32.ShowWindow(win["hwnd"], _SW_HIDE)
                    win["shown"] = False
        self._visible = False

    def update(self, visible: bool, paused: bool, now: float) -> None:
        if not visible:
            self.hide()
            return
        if not self._visible:
            monitors = self._monitors()
            if monitors and monitors != self._layout:
                self._rebuild(monitors)
        if not self._windows:
            return

        period = EDGE_PERIOD_PAUSED if paused else EDGE_PERIOD_ACTIVE
        wave = 0.5 - 0.5 * math.cos(2.0 * math.pi * (now % period) / period)
        scale = (0.50 + 0.22 * wave) if paused else (0.68 + 0.32 * wave)
        alpha = int(round(255 * scale))
        profile_changed = (not self._visible) or paused != self._paused
        if profile_changed:
            self._show_windows(paused, alpha)
            self._visible = True
            self._paused = paused
            self._last_alpha = alpha
            return
        if alpha == self._last_alpha:
            return
        for win in self._windows:
            win["dib"].push(win["hwnd"], win["x"], win["y"],
                            win["paused" if paused else "active"], alpha)
        self._last_alpha = alpha


# ============================================================================
# Cursor arrow image
# ============================================================================
CURSOR_W, CURSOR_H = 56, 38
CURSOR_TIP = (2, 4)


def _render_cursor(paused: bool) -> tuple[Image.Image, bytes]:
    """Render the small "AI" arrow with 4x supersampling."""
    S = 4
    img = Image.new("RGBA", (CURSOR_W * S, CURSOR_H * S), (0, 0, 0, 0))
    fill = (138, 138, 138, 255) if paused else (249, 115, 22, 255)
    pts = [(2, 4), (2, 25), (7.6, 19.6), (11.6, 28.4),
           (15.2, 26.8), (11.2, 18.2), (18.4, 18.2)]
    pts_s = [(x * S, y * S) for x, y in pts]

    # soft shadow under the arrow
    shadow = Image.new("RGBA", img.size, (0, 0, 0, 0))
    ImageDraw.Draw(shadow).polygon(
        [(x + 0.9 * S, y + 1.3 * S) for x, y in pts], fill=(0, 0, 0, 95))
    shadow = shadow.filter(ImageFilter.GaussianBlur(1.5 * S))
    img.alpha_composite(shadow)

    draw = ImageDraw.Draw(img)
    draw.polygon(pts_s, fill=fill)
    outline = pts + [pts[0]]
    draw.line([(x * S, y * S) for x, y in outline], fill=(255, 255, 255, 255),
              width=round(1.35 * S), joint="curve")

    # rounded "AI" badge
    draw.rounded_rectangle([19 * S, 20 * S, 45 * S, 35 * S], radius=5 * S,
                           fill=fill)
    draw.text((32 * S, 27.8 * S), "AI", font=_font("segoeuib.ttf", 9.5 * S),
              fill=(255, 255, 255, 255), anchor="mm")

    out = img.resize((CURSOR_W, CURSOR_H), Image.Resampling.LANCZOS)
    return out, _premul_bgra(out)


# ============================================================================
# Overlay controller
# ============================================================================
def _read_json(path):
    try:
        stat = path.stat()
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        return stat.st_mtime_ns, data
    except (OSError, ValueError, TypeError):
        return None


def _read_cursor_request():
    """Read a cross-process cursor move written by another MCP server instance."""
    data = _read_json(CURSOR_REQUEST_PATH)
    if data is None:
        return None
    mtime_ns, payload = data
    try:
        return mtime_ns, (int(payload["x"]), int(payload["y"]))
    except (KeyError, TypeError, ValueError):
        return None


def _age(data, now: float) -> float:
    if not data:
        return 1e9
    try:
        stamp = float(data.get("updated_at") or 0)
    except (TypeError, ValueError):
        return 1e9
    if stamp <= 0:
        return 1e9
    return max(0.0, now - stamp)


def _voice_hud_line(data, now: float, paused: bool) -> str:
    """Return the HUD status line for a voice activity marker, or empty when idle."""
    if paused or not data or _age(data, now) > VOICE_STALE_S:
        return ""
    mode = str(data.get("mode") or "")
    text = str(data.get("text") or "").strip()
    if mode == "ambient":
        return "Слушаю…"
    if mode == "listening":
        return "Слушаю ответ…"
    if mode == "transcribing":
        return "Распознаю речь…"
    if mode == "speaking":
        return f"Говорю: {text}" if text else "Говорю…"
    return ""


class ClaudeCursor:
    def __init__(self, state: killswitch.ControlState = killswitch.STATE,
                 mic_state: killswitch.MicState = killswitch.MIC_STATE,
                 rate_state: killswitch.RateState = killswitch.RATE_STATE):
        self._q: queue.Queue = queue.Queue()
        self._state = state
        self._mic_state = mic_state
        self._rate_state = rate_state
        self.ready = threading.Event()
        self.hwnd = 0
        self.capture_excluded = False

        # HUD state
        self._card_x: int | None = None
        self._card_y: int | None = None
        self._card_h = 0
        self._window_w = 0
        self._window_h = 0
        self._hud_shown = False
        self._hud_want_visible = False
        self._hud_sig = None
        self._hud_dirty = False
        self._hover: str | None = None
        self._press: str | None = None
        self._buttons: list[tuple] = []
        self._dragging = False
        self._drag_off = (0, 0)
        self._last_placed = None
        self._last_poll = 0.0
        self._hud_affinity = False
        self._hud_hwnd = 0

        # cursor state
        self._paused = False
        self._cursor_hwnd = 0
        self._cursor_dib: _Dib | None = None
        self._cursor_imgs: dict[bool, bytes] = {}
        self._cursor_visible = False
        self._cursor_pos = [0, 0]
        self._cursor_last = 0.0
        self._cursor_req_stamp = None
        self._glide_from = (0, 0)
        self._glide_to = (0, 0)
        self._glide_index = 0
        self._gliding = False
        self._dib_hud: _Dib | None = None

        self._screen_dc = 0
        self._hinstance = 0
        self._edge: _EdgeGlow | None = None
        self._win32 = None

        threading.Thread(target=self._run, name="claude-cursor", daemon=True).start()

    # ---- called from any thread
    def move_to(self, x: int, y: int) -> None:
        self._q.put((int(x), int(y)))

    # ---- overlay thread (Win32 message loop) ----
    def _run(self) -> None:
        import win32api
        import win32con
        import win32gui

        self._win32 = (win32api, win32con, win32gui)
        self._hinstance = _kernel32.GetModuleHandleW(None)
        self._screen_dc = _user32.GetDC(None)

        try:
            saved = json.loads(HUD_POS_PATH.read_text(encoding="utf-8"))
            self._card_x = int(saved["x"])
            self._card_y = int(saved["y"])
        except (OSError, ValueError, TypeError, KeyError):
            pass

        try:
            self._edge = _EdgeGlow(self._screen_dc, self._hinstance)
        except Exception:
            self._edge = None

        # ---- click-through cursor window ----
        ex = (_WS_EX_LAYERED | _WS_EX_TRANSPARENT | _WS_EX_TOOLWINDOW
              | _WS_EX_TOPMOST | _WS_EX_NOACTIVATE)
        self._cursor_hwnd = _user32.CreateWindowExW(
            ex, "STATIC", "WinFrame cursor", _WS_POPUP, 0, 0, CURSOR_W, CURSOR_H,
            None, None, self._hinstance, None)
        if self._cursor_hwnd:
            self._cursor_dib = _Dib(CURSOR_W, CURSOR_H, self._screen_dc)
            for paused_flag in (False, True):
                _img, premul = _render_cursor(paused_flag)
                self._cursor_imgs[paused_flag] = premul
            self._cursor_dib.push(self._cursor_hwnd, 0, 0,
                                  self._cursor_imgs[False], 255)
            if DEBUG_CAPTURE:
                self.capture_excluded = False
            else:
                self.capture_excluded = bool(_user32.SetWindowDisplayAffinity(
                    self._cursor_hwnd, WDA_EXCLUDEFROMCAPTURE))
        self.ready.set()

        # ---- HUD window (custom class so it can receive mouse input) ----
        wc = win32gui.WNDCLASS()
        wc.hInstance = win32api.GetModuleHandle(None)
        wc.lpszClassName = f"WinFrameHud{os.getpid()}"
        wc.lpfnWndProc = self._wndproc
        self._cur_hand = win32gui.LoadCursor(0, win32con.IDC_HAND)
        self._cur_sizeall = win32gui.LoadCursor(0, win32con.IDC_SIZEALL)
        wc.hCursor = win32gui.LoadCursor(0, win32con.IDC_ARROW)
        try:
            win32gui.RegisterClass(wc)
        except win32gui.error:
            pass
        ex_hud = _WS_EX_LAYERED | _WS_EX_TOOLWINDOW | _WS_EX_TOPMOST | _WS_EX_NOACTIVATE
        self._hud_hwnd = win32gui.CreateWindowEx(
            ex_hud, wc.lpszClassName, "WinFrame HUD", win32con.WS_POPUP,
            0, 0, 10, 10, 0, 0, wc.hInstance, None)
        _user32.SetTimer(self._hud_hwnd, _TIMER_TICK, TICK_MS, None)
        req = _read_cursor_request()
        self._cursor_req_stamp = req[0] if req is not None else None
        self._tick()
        win32gui.PumpMessages()

    # ---- HUD helpers ----
    def _hit_button(self, cx: int, cy: int) -> str | None:
        for x1, y1, x2, y2, action in self._buttons:
            if x1 <= cx <= x2 and y1 <= cy <= y2:
                return action
        return None

    def _screen_size(self) -> tuple[int, int]:
        return _user32.GetSystemMetrics(0), _user32.GetSystemMetrics(1)

    def _save_hud_pos(self) -> None:
        try:
            HUD_POS_PATH.parent.mkdir(parents=True, exist_ok=True)
            tmp = HUD_POS_PATH.with_suffix(".tmp")
            tmp.write_text(json.dumps({"x": self._card_x, "y": self._card_y}),
                           encoding="utf-8")
            tmp.replace(HUD_POS_PATH)
        except OSError:
            pass

    def _move_hud_window(self) -> None:
        if not self._hud_hwnd or not self._hud_shown:
            return
        wx, wy = self._card_x - SHADOW_PAD, self._card_y - SHADOW_PAD
        key = (wx, wy, self._window_w, self._window_h)
        if key == self._last_placed:
            return
        self._last_placed = key
        _user32.SetWindowPos(
            self._hud_hwnd, _HWND_TOPMOST, wx, wy, self._window_w, self._window_h,
            _SWP_NOACTIVATE | _SWP_SHOWWINDOW)

    def _update_drag_position(self) -> None:
        if not self._dragging or self._card_x is None:
            return
        try:
            cx, cy = self._win32[2].GetCursorPos()
        except Exception:
            return
        sw, sh = self._screen_size()
        nx = max(0, min(max(0, sw - HUD_W), cx - self._drag_off[0]))
        ny = max(0, min(max(0, sh - 40), cy - self._drag_off[1]))
        if (nx, ny) != (self._card_x, self._card_y):
            self._card_x, self._card_y = nx, ny
            self._move_hud_window()

    def _do_action(self, action: str) -> None:
        if action == "pause":
            paused = self._state.toggle()
            self._hud_dirty = True
            if not paused:
                try:
                    import voice
                    voice.ensure_daemon()
                except Exception:
                    pass
            return
        if action == "mic":
            self._mic_state.toggle()
            self._hud_dirty = True
            return
        if action == "interrupt":
            killswitch.request_speech_interrupt()
            self._hud_dirty = True
            return
        if action == "slower":
            self._rate_state.adjust(-1)
            self._hud_dirty = True
            return
        if action == "faster":
            self._rate_state.adjust(1)
            self._hud_dirty = True
            return
        if action == "close":
            # Hide the panel/glow but keep the MCP server connected: agents can
            # still call it and will be asked for access by the user dialog.
            self._state.close_access()
            killswitch.clear_runtime_files()
            self._hide_hud()
            self._hide_cursor()
            if self._edge is not None:
                self._edge.hide()

    def _hide_hud(self) -> None:
        self._hud_want_visible = False
        self._hud_dirty = False
        if self._hud_shown and self._hud_hwnd:
            _user32.ShowWindow(self._hud_hwnd, _SW_HIDE)
        self._hud_shown = False
        self._hud_sig = None
        self._last_placed = None
        self._buttons = []
        self._hover = None
        self._press = None
        self._dragging = False

    def _render_hud(self, hud_mtime, title: str, target: str, tasks: list[str],
                    active: int, extra: int, paused: bool, voice_line: str = "",
                    mic_muted: bool = False, tts_rate: int = 0) -> None:
        sw, sh = self._screen_size()
        if self._card_x is None or self._card_y is None:
            self._card_x = max(8, (sw - HUD_W) // 2)
            self._card_y = 22
        self._card_x = max(0, min(max(0, sw - HUD_W), self._card_x))
        self._card_y = max(0, min(max(0, sh - 40), self._card_y))

        img, buttons, card_h = _render_hud_image(
            title, target, tasks, active, extra, paused, self._hover, self._press,
            voice_line, mic_muted, tts_rate)
        self._buttons = buttons
        self._card_h = card_h
        win_w, win_h = img.size
        premul = _premul_bgra(img)
        if (self._dib_hud is None or self._dib_hud.w != win_w
                or self._dib_hud.h != win_h):
            if self._dib_hud is not None:
                self._dib_hud.close()
            self._dib_hud = _Dib(win_w, win_h, self._screen_dc)
        wx, wy = self._card_x - SHADOW_PAD, self._card_y - SHADOW_PAD
        self._dib_hud.push(self._hud_hwnd, wx, wy, premul, 255)
        self._window_w, self._window_h = win_w, win_h
        _user32.SetWindowPos(
            self._hud_hwnd, _HWND_TOPMOST, wx, wy, win_w, win_h,
            _SWP_NOACTIVATE | _SWP_SHOWWINDOW)
        self._last_placed = (wx, wy, win_w, win_h)
        if not self._hud_shown:
            _user32.ShowWindow(self._hud_hwnd, _SW_SHOWNOACTIVATE)
            if not DEBUG_CAPTURE and not self._hud_affinity:
                self._hud_affinity = bool(_user32.SetWindowDisplayAffinity(
                    self._hud_hwnd, WDA_EXCLUDEFROMCAPTURE))
            self._hud_shown = True
        self._hud_want_visible = True
        self._hud_sig = (hud_mtime, title, target, paused, tuple(tasks), active,
                         extra, voice_line, mic_muted, tts_rate, self._hover, self._press)

    def _poll_hud(self, now: float, paused: bool) -> None:
        if self._state.is_closed():
            self._hide_hud()
            self._hide_cursor()
            if self._edge is not None:
                self._edge.hide()
            return
        self._hud_dirty = False
        entry = _read_json(HUD_PATH)
        activity = _read_json(ACTIVITY_PATH)
        voice_entry = _read_json(VOICE_PATH)
        mic_muted = bool(self._mic_state.is_muted())
        tts_rate = int(self._rate_state.get())
        hud_data = None
        hud_mtime = None
        if entry is not None:
            hud_mtime, data = entry
            if _age(data, now) <= HUD_STALE_S:
                hud_data = data
        act_data = activity[1] if activity is not None else None
        voice_data = voice_entry[1] if voice_entry is not None else None
        voice_line = _voice_hud_line(voice_data, now, paused)

        if hud_data is not None:
            title = str(hud_data.get("title") or "AI работает").strip() or "AI работает"
            tasks = [str(t).strip() for t in (hud_data.get("tasks") or [])
                     if str(t).strip()]
            try:
                active = int(hud_data.get("active", 0))
            except (TypeError, ValueError):
                active = 0
            target = str(hud_data.get("target") or "").strip()
        else:
            title = "AI на паузе" if paused else "AI управляет экраном"
            tasks, active = [], 0
            target = ""
        if not target and act_data is not None:
            target = str(act_data.get("target") or "").strip()

        shown_tasks = tasks[:HUD_MAX_TASKS]
        extra = len(tasks) - len(shown_tasks)
        signature = (hud_mtime, title, target, paused, tuple(shown_tasks),
                     active, extra, voice_line, mic_muted, tts_rate, self._hover,
                     self._press)
        if signature == self._hud_sig and self._hud_shown:
            self._hud_want_visible = True
            return
        self._render_hud(hud_mtime, title, target, shown_tasks, active, extra,
                         paused, voice_line, mic_muted, tts_rate)

    # ---- cursor helpers ----
    def _start_glide(self, target) -> None:
        self._glide_from = (self._cursor_pos[0], self._cursor_pos[1])
        self._glide_to = target
        self._glide_index = 0
        self._gliding = True
        self._cursor_last = time.time()
        if self._cursor_hwnd:
            if not self._cursor_visible:
                _user32.ShowWindow(self._cursor_hwnd, _SW_SHOWNOACTIVATE)
                self._cursor_visible = True
            self._place_cursor(self._glide_from[0], self._glide_from[1])
            _user32.SetTimer(self._hud_hwnd, _TIMER_GLIDE, GLIDE_MS, None)

    def _place_cursor(self, tip_x: int, tip_y: int) -> None:
        _user32.SetWindowPos(
            self._cursor_hwnd, _HWND_TOPMOST,
            int(tip_x) - CURSOR_TIP[0], int(tip_y) - CURSOR_TIP[1],
            CURSOR_W, CURSOR_H, _SWP_NOACTIVATE | _SWP_SHOWWINDOW)

    def _advance_glide(self) -> None:
        if not self._gliding:
            _user32.KillTimer(self._hud_hwnd, _TIMER_GLIDE)
            return
        self._glide_index += 1
        if self._glide_index >= GLIDE_STEPS:
            tx, ty = self._glide_to
            self._gliding = False
            _user32.KillTimer(self._hud_hwnd, _TIMER_GLIDE)
        else:
            f = self._glide_index / GLIDE_STEPS
            tx = round(self._glide_from[0] + (self._glide_to[0] - self._glide_from[0]) * f)
            ty = round(self._glide_from[1] + (self._glide_to[1] - self._glide_from[1]) * f)
        self._cursor_pos[0], self._cursor_pos[1] = int(tx), int(ty)
        self._place_cursor(tx, ty)

    def _apply_cursor_profile(self) -> None:
        if self._cursor_dib and self._cursor_hwnd:
            self._cursor_dib.push(
                self._cursor_hwnd, self._cursor_pos[0] - CURSOR_TIP[0],
                self._cursor_pos[1] - CURSOR_TIP[1],
                self._cursor_imgs[self._paused], 255)
            if self._cursor_visible:
                _user32.SetWindowPos(
                    self._cursor_hwnd, _HWND_TOPMOST,
                    self._cursor_pos[0] - CURSOR_TIP[0],
                    self._cursor_pos[1] - CURSOR_TIP[1],
                    CURSOR_W, CURSOR_H, _SWP_NOACTIVATE | _SWP_SHOWWINDOW)

    def _hide_cursor(self) -> None:
        if self._cursor_visible and self._cursor_hwnd:
            _user32.ShowWindow(self._cursor_hwnd, _SW_HIDE)
        self._cursor_visible = False

    # ---- periodic tick ----
    def _tick(self) -> None:
        now = time.time()

        # drain pending cursor moves
        target = None
        try:
            while True:
                target = self._q.get_nowait()
        except queue.Empty:
            pass
        if target is not None:
            self._start_glide(target)
        req = _read_cursor_request()
        if req is not None and req[0] != self._cursor_req_stamp:
            self._cursor_req_stamp = req[0]
            self._start_glide(req[1])

        if self._dragging:
            # Poll mouse button + cursor without SetCapture: capture in this
            # process would also capture the agent's synthetic real-mouse input.
            if _user32.GetAsyncKeyState(0x01) & 0x8000:
                self._update_drag_position()
            else:
                self._dragging = False
                self._save_hud_pos()
                self._hud_dirty = True

        if (self._cursor_visible
                and not self._gliding
                and now - self._cursor_last > IDLE_HIDE_S):
            self._hide_cursor()

        paused = bool(self._state.is_paused())
        if paused != self._paused:
            self._paused = paused
            self._apply_cursor_profile()
            self._hud_dirty = True

        # hover feedback from the real cursor position (never moved by us)
        if self._hud_shown and self._hud_hwnd:
            hover = None
            if not self._dragging and self._card_x is not None:
                try:
                    cx, cy = self._win32[2].GetCursorPos()
                except Exception:
                    cx, cy = -100000, -100000
                if (self._card_x <= cx < self._card_x + HUD_W
                        and self._card_y <= cy < self._card_y + self._card_h):
                    hover = self._hit_button(cx - self._card_x, cy - self._card_y)
            if hover != self._hover:
                self._hover = hover
                self._hud_dirty = True

        if now - self._last_poll >= HUD_POLL_S or self._hud_dirty:
            self._last_poll = now
            self._poll_hud(now, paused)

        if self._edge is not None:
            try:
                self._edge.update(self._hud_want_visible, paused, now)
            except Exception:
                pass

    # ---- Win32 window procedure for the HUD ----
    def _wndproc(self, hwnd, msg, wparam, lparam):
        win32api, win32con, win32gui = self._win32
        try:
            if msg == win32con.WM_TIMER:
                if wparam == _TIMER_TICK:
                    self._tick()
                elif wparam == _TIMER_GLIDE:
                    self._advance_glide()
                return 0

            if msg == win32con.WM_LBUTTONDOWN:
                x = ctypes.c_short(lparam & 0xFFFF).value - SHADOW_PAD
                y = ctypes.c_short((lparam >> 16) & 0xFFFF).value - SHADOW_PAD
                action = self._hit_button(x, y)
                if action is not None:
                    self._press = action
                    self._hover = action
                    self._drag_off = (0, 0)
                else:
                    self._press = None
                    cx, cy = win32gui.GetCursorPos()
                    self._dragging = True
                    self._drag_off = (
                        cx - (self._card_x or 0), cy - (self._card_y or 0))
                self._hud_dirty = True
                return 0

            if msg == win32con.WM_MOUSEMOVE:
                if self._dragging:
                    self._update_drag_position()
                return 0

            if msg == win32con.WM_LBUTTONUP:
                x = ctypes.c_short(lparam & 0xFFFF).value - SHADOW_PAD
                y = ctypes.c_short((lparam >> 16) & 0xFFFF).value - SHADOW_PAD
                action = self._press
                if action is not None:
                    self._press = None
                    if self._hit_button(x, y) == action:
                        self._do_action(action)
                    self._hud_dirty = True
                if self._dragging:
                    self._dragging = False
                    self._save_hud_pos()
                    self._hud_dirty = True
                return 0

            if msg == win32con.WM_NCHITTEST:
                sx = ctypes.c_short(lparam & 0xFFFF).value
                sy = ctypes.c_short((lparam >> 16) & 0xFFFF).value
                if (self._card_x is not None
                        and self._card_x <= sx < self._card_x + HUD_W
                        and self._card_y <= sy < self._card_y + self._card_h):
                    return win32con.HTCLIENT
                return win32con.HTTRANSPARENT

            if msg == win32con.WM_SETCURSOR:
                if (lparam & 0xFFFF) == win32con.HTCLIENT:
                    win32gui.SetCursor(
                        self._cur_hand if self._hover else self._cur_sizeall)
                    return True
                return False

            if msg == win32con.WM_DESTROY:
                win32gui.PostQuitMessage(0)
                return 0
        except Exception:
            pass
        return win32gui.DefWindowProc(hwnd, msg, wparam, lparam)
