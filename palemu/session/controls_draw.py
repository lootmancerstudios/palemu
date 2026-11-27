# SPDX-License-Identifier: GPL-3.0-or-later
"""Drawing and hit-testing for the game controls overlay (proxy/overlay.py).

Pure rendering, as frame.py: ARGB8888 pixels of the overlay, which lies on Android's picture at
its on-screen size. While playing it shows where each control is; while editing it dims the game
and adds a palette of controls to place, and Save / Cancel.
"""
import math
from typing import Optional

from .. import controlmap as cm
from .frame import _finish, _rounded, _surface, _text

GOLD = (0.95, 0.70, 0.24)
TEAL = (0.42, 0.76, 0.77)
EMBER = (0.93, 0.42, 0.31)
HINT_R = 15                     # a tap hint's radius, logical px
HANDLE_R = 9                    # a swipe's end handle
PALETTE = [("tap", "Tap"), ("stick", "Stick"), ("aim", "Aim"), ("fire", "Fire"), ("swipe", "Swipe"),
           ("repeat", "Repeat"), ("walk", "Walk"), ("macro", "Macro"), ("skill", "Skill"),
           ("cancel", "Skill cancel"), ("move", "Move"), (None, None), ("save", "Save"), ("leave", "Cancel")]
BTN_H, BTN_PAD, BTN_GAP, PAL_MARGIN = 30, 12, 6, 10
FONT = 12
HELP = ("Click a control to place it · drag to move · wheel to resize · "
        "press a key or mouse button to bind · Del removes")


def _text_w(text: str, size: float = FONT, bold: bool = True) -> float:
    import cairo
    cr = cairo.Context(cairo.ImageSurface(cairo.FORMAT_ARGB32, 1, 1))
    cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD if bold else cairo.FONT_WEIGHT_NORMAL)
    cr.set_font_size(size)
    return cr.text_extents(text).x_advance


def palette_layout(width: int) -> list:
    """(action, x, y, w, h) of the palette's buttons, in rows across the top of an overlay width
    wide. A gap between groups is a None action."""
    rows, row, x = [], [], 0.0
    for action, text in PALETTE:
        w = BTN_GAP * 2 if action is None else _text_w(text) + 2 * BTN_PAD
        if row and x + w > width - 2 * PAL_MARGIN:
            rows.append((row, x - BTN_GAP))
            row, x = [], 0.0
        row.append((action, x, w))
        x += w + BTN_GAP
    rows.append((row, x - BTN_GAP))
    out = []
    for n, (row, total) in enumerate(rows):
        left = max(PAL_MARGIN, (width - total) / 2)
        for action, x, w in row:
            if action:
                out.append((action, left + x, PAL_MARGIN + n * (BTN_H + BTN_GAP), w, BTN_H))
    return out


def hit_palette(x: float, y: float, width: int) -> Optional[str]:
    for action, bx, by, bw, bh in palette_layout(width):
        if bx <= x < bx + bw and by <= y < by + bh:
            return action
    return None


def control_at(controls: list, x: float, y: float, w: int, h: int) -> Optional[tuple]:
    """(index, "start" | "end") of the control under (x, y), the topmost first."""
    short = min(w, h)
    for i in reversed(range(len(controls))):
        c = controls[i]
        if c.type in ("swipe",) + cm.HERO and math.hypot(x - c.x2 * w, y - c.y2 * h) <= HANDLE_R + 4:
            return i, "end"
        reach = c.r * short if c.type in ("stick", "aim", "walk") else HINT_R + 4
        if math.hypot(x - c.x * w, y - c.y * h) <= reach:
            return i, "start"
    return None


def _pill(cr, text: str, cx: float, cy: float, fill: tuple, size: float = 11) -> None:
    tw = _text_w(text, size)
    pw, ph = max(2 * HINT_R, tw + 14), 2 * HINT_R if size >= 11 else 20
    cr.set_source_rgba(*fill)
    _rounded(cr, cx - pw / 2, cy - ph / 2, pw, ph, ph / 2)
    cr.fill_preserve()
    cr.set_source_rgba(1, 1, 1, 0.75)
    cr.set_line_width(1.2)
    cr.stroke()
    cr.set_source_rgba(1, 1, 1, 0.95)
    _text(cr, text, cx, cy, size, bold=True)


def _draw_control(cr, c, w: int, h: int, alpha: float, selected: bool, editing: bool = False) -> None:
    cx, cy, short = c.x * w, c.y * h, min(w, h)
    dark = (0.05, 0.13, 0.14, 0.55 * alpha)
    ring = GOLD if selected else (1, 1, 1)
    if c.type in cm.HERO:
        _draw_skill(cr, c, w, h, ring, dark, alpha, selected, editing)
        return
    if c.type == "walk":
        _draw_walk(cr, c, cx, cy, max(c.r * short, 2 * HINT_R), ring, dark, alpha, selected)
        return
    if c.type in ("stick", "aim"):
        r = c.r * short
        cr.set_source_rgba(*ring, (0.9 if selected else 0.45) * alpha)
        cr.set_line_width(2 if selected else 1.5)
        if c.type == "aim":
            cr.set_dash([6, 5])
        cr.arc(cx, cy, r, 0, 2 * math.pi)
        cr.stroke()
        cr.set_dash([])
        if c.type == "stick":
            for k, (dx, dy) in zip(c.keys, ((0, -1), (-1, 0), (0, 1), (1, 0))):
                _pill(cr, cm.label(k), cx + dx * r, cy + dy * r, dark, 10)
            cr.set_source_rgba(*ring, 0.5 * alpha)
            cr.arc(cx, cy, 4, 0, 2 * math.pi)
            cr.fill()
        else:
            _pill(cr, cm.label(c.key) + (" ⇄" if c.mode == "toggle" else ""), cx, cy, dark)
        return
    if c.type == "swipe":
        ex, ey = c.x2 * w, c.y2 * h
        cr.set_source_rgba(*ring, 0.7 * alpha)
        cr.set_line_width(2)
        cr.move_to(cx, cy)
        cr.line_to(ex, ey)
        cr.stroke()
        a = math.atan2(ey - cy, ex - cx)
        for side in (-1, 1):
            cr.move_to(ex, ey)
            cr.line_to(ex - 10 * math.cos(a + side * 0.45), ey - 10 * math.sin(a + side * 0.45))
        cr.stroke()
        cr.arc(ex, ey, HANDLE_R if selected else 4, 0, 2 * math.pi)
        cr.fill()
    fill = (*EMBER, 0.6 * alpha) if c.type == "fire" else (*TEAL, 0.5 * alpha) if c.type == "macro" else dark
    text = cm.label(c.key) + {"repeat": " ×", "macro": " ▶"}.get(c.type, "")
    _pill(cr, text, cx, cy, fill)
    if c.type == "cancel":          # struck through: what is held is called off here
        tw = max(2 * HINT_R, _text_w(text, 11) + 14) / 2
        cr.set_source_rgba(*EMBER, 0.9 * alpha)
        cr.set_line_width(2)
        cr.move_to(cx - tw + 3, cy + HINT_R - 3)
        cr.line_to(cx + tw - 3, cy - HINT_R + 3)
        cr.stroke()
    if selected:
        cr.set_source_rgba(*GOLD, 1)
        cr.set_line_width(2)
        cr.arc(cx, cy, HINT_R + 4, 0, 2 * math.pi)
        cr.stroke()


def _draw_skill(cr, c, w: int, h: int, ring: tuple, dark: tuple, alpha: float, selected: bool,
                editing: bool) -> None:
    """A skill's button (or a move's joystick) with the ring its finger is dragged in; while
    editing, a cross where the hero stands and, for a selected skill, the ring of the pointer's
    full reach round it."""
    cx, cy, short = c.x * w, c.y * h, min(w, h)
    cr.set_source_rgba(*ring, (0.9 if selected else 0.35) * alpha)
    cr.set_line_width(2 if selected else 1.2)
    cr.arc(cx, cy, max(c.r * short, HINT_R + 3), 0, 2 * math.pi)
    cr.stroke()
    _pill(cr, cm.label(c.key) + {"quick": " »", "toggle": " ⇄"}.get(c.mode, ""), cx, cy, dark)
    if not editing:
        return
    hx, hy = c.x2 * w, c.y2 * h
    cr.set_source_rgba(*ring, (0.95 if selected else 0.5) * alpha)
    cr.set_line_width(2)
    for dx, dy in ((1, 0), (0, 1)):
        cr.move_to(hx - dx * HANDLE_R, hy - dy * HANDLE_R)
        cr.line_to(hx + dx * HANDLE_R, hy + dy * HANDLE_R)
    cr.stroke()
    if selected and c.type == "skill":
        cr.set_line_width(1.5)
        cr.set_dash([6, 5])
        cr.arc(hx, hy, c.reach * short, 0, 2 * math.pi)
        cr.stroke()
        cr.set_dash([])


def _draw_walk(cr, c, cx: float, cy: float, r: float, ring: tuple, dark: tuple, alpha: float,
               selected: bool) -> None:
    """A compass: the ring with N marked, its four keys round it, "GPS" (and the run key) inside."""
    cr.set_source_rgba(*TEAL, (0.9 if selected else 0.6) * alpha)
    cr.set_line_width(2 if selected else 1.5)
    cr.arc(cx, cy, r, 0, 2 * math.pi)
    cr.stroke()
    cr.move_to(cx, cy - r - 7)              # north's tick
    cr.line_to(cx - 4, cy - r + 1)
    cr.line_to(cx + 4, cy - r + 1)
    cr.close_path()
    cr.set_source_rgba(*ring, 0.8 * alpha)
    cr.fill()
    for k, (dx, dy) in zip(c.keys, ((0, -1), (-1, 0), (0, 1), (1, 0))):
        _pill(cr, cm.label(k), cx + dx * r, cy + dy * r, dark, 10)
    inner = "GPS" if c.key is None else "GPS · " + cm.label(c.key)
    _pill(cr, inner, cx, cy, (TEAL[0] * 0.4, TEAL[1] * 0.4, TEAL[2] * 0.4, 0.7 * alpha), 9)


def render_overlay(w: int, h: int, scale: float, controls: list, editing: bool = False,
                   selected: Optional[int] = None, hover: Optional[str] = None,
                   message: str = "", status: str = "") -> tuple:
    """The overlay's pixels (frame._finish): the controls' hints, and while editing the dimmed
    game, the palette and a line of help (message, if any, instead)."""
    surf, cr = _surface(w, h, scale)
    if editing:
        cr.set_source_rgba(0, 0, 0, 0.35)
        cr.paint()
    for i, c in enumerate(controls):
        _draw_control(cr, c, w, h, 1.0 if editing else 0.8, editing and i == selected, editing)
    if editing:
        for action, bx, by, bw, bh in palette_layout(w):
            fill = {"save": (*GOLD, 0.95), "leave": (0.2, 0.2, 0.2, 0.9)}.get(action, (0.07, 0.18, 0.19, 0.92))
            if action == hover:
                fill = (*TEAL, 0.95)
            cr.set_source_rgba(*fill)
            _rounded(cr, bx, by, bw, bh, bh / 2)
            cr.fill()
            cr.set_source_rgba(*((0.05, 0.16, 0.17, 1) if action in ("save",) or action == hover else (1, 1, 1, 0.95)))
            _text(cr, dict(PALETTE)[action], bx + bw / 2, by + bh / 2, FONT, bold=True)
        line = message or HELP
        size = 11.5
        while size > 8 and _text_w(line, size, bold=False) > w - 24:
            size -= 0.5
        tw = min(w - 16, _text_w(line, size, bold=False) + 20)
        cr.set_source_rgba(0, 0, 0, 0.7)
        _rounded(cr, (w - tw) / 2, h - 34, tw, 24, 12)
        cr.fill()
        cr.set_source_rgba(1, 1, 1, 0.95)
        _text(cr, line, w / 2, h - 22, size)
    elif status:
        _status_pill(cr, status)
    return _finish(surf)


REC_DOT = "\u25cf "     # "● " leads a status that is recording: drawn as a red dot (the toy font
                        # API has no fallback for symbols the UI font lacks, so the glyph showed as a box)


def _status_pill(cr, status: str) -> None:
    dot = status.startswith(REC_DOT)
    text = status[len(REC_DOT):] if dot else status
    tw = _text_w(text, 11) + 20 + (12 if dot else 0)
    cr.set_source_rgba(0, 0, 0, 0.6)
    _rounded(cr, 8, 8, tw, 22, 11)
    cr.fill()
    x = 8
    if dot:
        cr.set_source_rgba(*EMBER, 1)
        cr.arc(8 + 13, 19, 4, 0, 2 * math.pi)
        cr.fill()
        x += 12
    cr.set_source_rgba(1, 1, 1, 0.9)
    _text(cr, text, x + (tw - (x - 8)) / 2, 19, 11, bold=True)
