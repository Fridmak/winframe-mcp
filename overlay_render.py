"""Pure Pillow rendering for WinFrame overlay visuals (HUD, edge glow, cursor)."""
from __future__ import annotations

import math
import os
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

HUD_W = 400
HUD_MAX_TASKS = 6
HUD_ROW_H = 26
HUD_BTN_H = 34
HUD_PAD_X = 20
SHADOW_PAD = 20
CARD_RADIUS = 16
SS = 3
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


def _premul_bgra(img: Image.Image) -> bytes:
    """Convert straight-alpha RGBA pixels to premultiplied BGRA for ULW_ALPHA."""
    if img.mode != "RGBA":
        img = img.convert("RGBA")
    r, g, b, a = img.split()
    r = ImageChops.multiply(r, a)
    g = ImageChops.multiply(g, a)
    b = ImageChops.multiply(b, a)
    return Image.merge("RGBA", (b, g, r, a)).tobytes()


# ----------------------------------------------------------------- edge glow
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


# ----------------------------------------------------------------- cursor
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


# ----------------------------------------------------------------- helpers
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
        if text:
            shown = text if len(text) <= 48 else "…" + text[-47:]
            return f"Слушаю: {shown}"
        return "Слушаю…"
    if mode == "listening":
        return "Слушаю ответ…"
    if mode == "transcribing":
        return "Распознаю речь…"
    if mode == "speaking":
        return f"Говорю: {text}" if text else "Говорю…"
    return ""


