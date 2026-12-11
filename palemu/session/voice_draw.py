# SPDX-License-Identifier: GPL-3.0-or-later
"""Drawing voice typing's pill (proxy/voice.py), in the look the user chose (voice/config.py).

The pill has a surface of its own over the bottom of the picture, redrawn about 15 times a second
while the mic button is held: only that band is drawn, not the whole picture.

- capsule: a dark capsule, the mic pulsing with the voice, a waveform of the last moments, the
  time held, and the words, the newest underlined;
- orb: a glowing orb whose rings swell with the voice, the words as captions above it;
- glow: the picture's bottom edge glowing with the voice, the words as large captions.
Cairo can't blur: a glow is drawn as gradients and layered translucent shapes.
"""
import math
from typing import Optional

from .frame import _draw_icon, _finish, _rounded, _surface

LOOKS = ("capsule", "orb", "glow")
MIC = "audio-input-microphone-symbolic"
CORAL = (1.0, 0.42, 0.36)
AMBER = (1.0, 0.70, 0.42)
RED = (0.90, 0.28, 0.30)
TEAL = (0.42, 0.90, 0.84)
INDIGO = (0.23, 0.36, 0.86)
PINK = (1.0, 0.37, 0.47)
VIOLET = (0.55, 0.35, 1.0)
GREEN = (0.29, 0.87, 0.50)
BAND = 0.5                      # the surface covers this much of the picture, at its bottom
MARGIN = 0.25                   # of the band, kept clear below the pill: a game's chat box sits low
BARS = 28                       # the waveform's bars (the levels of the last BARS frames)
LINES = 3                       # lines of words shown: the latest, when more were said


def band_height(h: int) -> int:
    return max(1, round(h * BAND))


def render(look: str, w: int, h: int, scale: float, state: dict) -> tuple:
    """The band's pixels (frame._finish). state: kind ("listening", "working", or a result such
    as "typed"), title, extra (a line of help), text, level (0..1), levels (recent levels, oldest
    first), held (seconds), phase (seconds, for what moves by itself)."""
    surf, cr = _surface(w, h, scale)
    kind = state.get("kind")
    if kind in ("listening", "working"):
        {"orb": _orb, "glow": _glow}.get(look, _capsule)(cr, w, h, state)
    elif kind:
        _result(cr, w, h, state)
    return _finish(surf)


# -- capsule --------------------------------------------------------------------------------

def _capsule(cr, w: int, h: int, s: dict) -> None:
    pw = min(w - 24, 380)
    lines = wrap(cr, s.get("text", ""), pw - 28, 13)[-LINES:]
    ph = 52 + 19 * max(1, len(lines)) + 16
    x, y = (w - pw) / 2, h - ph - max(16, h * MARGIN)
    cr.set_source_rgba(0.055, 0.06, 0.075, 0.94)
    _rounded(cr, x, y, pw, ph, 22)
    cr.fill_preserve()
    cr.set_source_rgba(1, 1, 1, 0.09)
    cr.set_line_width(1)
    cr.stroke()
    listening = s["kind"] == "listening"
    level = s.get("level", 0.0) if listening else 0.0
    cx, cy = x + 14 + 15, y + 12 + 15
    cr.set_source_rgba(*RED, 0.28)
    cr.arc(cx, cy, 15 + 6 * (0.3 + level), 0, 2 * math.pi)
    cr.fill()
    cr.set_source_rgba(*(RED if listening else (0.35, 0.35, 0.38)), 1)
    cr.arc(cx, cy, 15, 0, 2 * math.pi)
    cr.fill()
    _draw_icon(cr, MIC, cx, cy, 15, (1, 1, 1, 1))
    _waveform(cr, x + 56, cy, pw - 56 - 52, 30, s.get("levels", ()) if listening else ())
    _label(cr, _clock(s.get("held", 0)), x + pw - 16, cy, 11, (1, 1, 1, 0.6), right=True)
    ty = y + 52
    if not listening:
        _shimmer_lines(cr, lines or ["Typing…"], x + 14, ty, 13, s.get("phase", 0))
    else:
        _words(cr, lines, x + 14, ty, 13, (1, 1, 1, 0.72), (1, 1, 1, 1), underline=CORAL)
    _label(cr, s.get("extra", ""), x + 14, y + ph - 13, 10, (1, 1, 1, 0.45))


def _waveform(cr, x: float, cy: float, width: float, height: float, levels) -> None:
    """Bars of the recent levels, newest on the right, coral at the bottom fading to amber."""
    import cairo
    levels = list(levels)[-BARS:]
    levels = [0.0] * (BARS - len(levels)) + levels
    gap = 2.0
    bw = max(1.5, (width - gap * (BARS - 1)) / BARS)
    grad = cairo.LinearGradient(0, cy - height / 2, 0, cy + height / 2)
    grad.add_color_stop_rgba(0, *AMBER, 1)
    grad.add_color_stop_rgba(1, *CORAL, 1)
    cr.set_source(grad)
    for i, v in enumerate(levels):
        bh = 3 + v * (height - 3)
        _rounded(cr, x + i * (bw + gap), cy - bh / 2, bw, bh, min(bw, bh) / 2)
    cr.fill()


# -- orb ------------------------------------------------------------------------------------

def _orb(cr, w: int, h: int, s: dict) -> None:
    import cairo
    listening = s["kind"] == "listening"
    level = s.get("level", 0.0) if listening else 0.0
    r = 29 * (1 + 0.12 * level)
    cx, cy = w / 2, h - max(16, h * MARGIN) - 40
    for grow, alpha in ((0.55, 0.85), (1.0, 0.5)):
        ring = r * (1.05 + grow * level)
        cr.set_source_rgba(*TEAL, max(0.0, alpha - 0.4 * level))
        cr.set_line_width(1.6)
        cr.arc(cx, cy, ring, 0, 2 * math.pi)
        cr.stroke()
    for k in range(4, 0, -1):            # a soft glow: wider, fainter discs under the orb
        cr.set_source_rgba(*TEAL, 0.05 * (1 + level))
        cr.arc(cx, cy, r + k * 5, 0, 2 * math.pi)
        cr.fill()
    grad = cairo.RadialGradient(cx - r * 0.3, cy - r * 0.4, r * 0.1, cx, cy, r)
    grad.add_color_stop_rgba(0, 0.62, 0.95, 0.90, 1)
    grad.add_color_stop_rgba(0.35, *TEAL, 1)
    grad.add_color_stop_rgba(1, *INDIGO, 1)
    cr.set_source(grad)
    cr.arc(cx, cy, r, 0, 2 * math.pi)
    cr.fill()
    _draw_icon(cr, MIC, cx, cy, 22, (1, 1, 1, 1))
    lines = wrap(cr, s.get("text", ""), min(w - 40, 300), 15, bold=True)[-LINES:]
    top = cy - r - 18 - 20 * len(lines)
    if listening:
        _captions(cr, lines, w / 2, top, 15)
    else:
        _shimmer_lines(cr, lines or ["Typing…"], None, top, 15, s.get("phase", 0), centre=w / 2)
    _label(cr, "Release to type", w / 2, cy + 29 * 2.1 + 12, 10, (1, 1, 1, 0.55), centre=True)


# -- glow -----------------------------------------------------------------------------------

def _glow(cr, w: int, h: int, s: dict) -> None:
    import cairo
    listening = s["kind"] == "listening"
    level = s.get("level", 0.0) if listening else 0.15
    strength = 0.45 + 0.55 * level
    cr.save()
    cr.translate(w / 2, h + 30)
    cr.scale(w * 0.75, h * (0.55 + 0.2 * level))      # an ellipse wider than the picture
    grad = cairo.RadialGradient(0, 0, 0, 0, 0, 1)
    grad.add_color_stop_rgba(0, *PINK, 0.75 * strength)
    grad.add_color_stop_rgba(0.45, *VIOLET, 0.45 * strength)
    grad.add_color_stop_rgba(0.75, *TEAL, 0.16 * strength)
    grad.add_color_stop_rgba(1, *TEAL, 0)
    cr.set_source(grad)
    cr.arc(0, 0, 1, 0, 2 * math.pi)
    cr.fill()
    cr.restore()
    lines = wrap(cr, s.get("text", ""), w - 36, 17, bold=True)[-LINES:]
    bottom = h - max(16, h * MARGIN)
    top = bottom - 23 * len(lines)
    if listening:
        _captions(cr, lines, w / 2, top, 17)
    else:
        _shimmer_lines(cr, lines or ["Typing…"], None, top, 17, s.get("phase", 0), centre=w / 2)
    chip_y = top - 34
    pulse = 0.35 + 0.65 * (0.5 + 0.5 * math.sin(s.get("phase", 0) * 6))
    _chip(cr, w / 2, chip_y, "Listening" if listening else "Typing", PINK, pulse)


# -- after the words: typed, nothing heard, no text box ---------------------------------------

def _result(cr, w: int, h: int, s: dict) -> None:
    ok = s["kind"] == "typed"
    title = s.get("title", "")
    text = s.get("text", "") if not ok else ""
    extra = s.get("extra", "")
    pw = min(w - 24, 360)
    lines = wrap(cr, text, pw - 28, 12)[-2:] + ([extra] if extra else [])
    ph = 34 + 17 * len(lines)
    x, y = (w - pw) / 2, h - ph - max(16, h * MARGIN)
    cr.set_source_rgba(0.055, 0.06, 0.075, 0.94)
    _rounded(cr, x, y, pw, ph, 17)
    cr.fill()
    cr.set_source_rgba(*(GREEN if ok else AMBER), 1)
    cr.arc(x + 20, y + 17, 5, 0, 2 * math.pi)
    cr.fill()
    _label(cr, title, x + 32, y + 17, 12, (1, 1, 1, 0.95), bold=True)
    for i, line in enumerate(lines):
        dim = 0.55 if extra and i == len(lines) - 1 else 0.8
        _label(cr, line, x + 14, y + 35 + 17 * i, 11, (1, 1, 1, dim))


# -- text -----------------------------------------------------------------------------------

def _font(cr, size: float, bold: bool = False) -> None:
    import cairo
    cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD if bold else cairo.FONT_WEIGHT_NORMAL)
    cr.set_font_size(size)


def text_width(cr, text: str, size: float, bold: bool = False) -> float:
    _font(cr, size, bold)
    return cr.text_extents(text).x_advance


def wrap(cr, text: str, width: float, size: float, bold: bool = False) -> list:
    """text in lines no wider than width (a word longer than that keeps a line of its own)."""
    lines, line = [], ""
    for word in text.split():
        trial = (line + " " + word).strip()
        if line and text_width(cr, trial, size, bold) > width:
            lines.append(line)
            line = word
        else:
            line = trial
    return lines + ([line] if line else [])


def _label(cr, text: str, x: float, cy: float, size: float, rgba: tuple, bold: bool = False,
           right: bool = False, centre: bool = False) -> None:
    """One line, its middle on cy: starting at x, or ending there (right), or centred on it."""
    if not text:
        return
    _font(cr, size, bold)
    tw = cr.text_extents(text).x_advance
    ascent, descent = cr.font_extents()[:2]
    left = x - tw if right else x - tw / 2 if centre else x
    cr.set_source_rgba(*rgba)
    cr.move_to(left, cy + (ascent - descent) / 2)
    cr.show_text(text)


def _words(cr, lines: list, x: float, top: float, size: float, old: tuple, new: tuple,
           underline: Optional[tuple] = None) -> None:
    """Lines of words, the last word brighter and underlined: the one just heard."""
    for i, line in enumerate(lines):
        cy = top + 19 * i
        last = i == len(lines) - 1
        head, _, tail = line.rpartition(" ") if last else (line, "", "")
        _label(cr, head, x, cy, size, old)
        if last:
            tx = x + (text_width(cr, head + " ", size) if head else 0)
            _label(cr, tail, tx, cy, size, new)
            if underline and tail:
                cr.set_source_rgba(*underline, 1)
                cr.rectangle(tx, cy + size * 0.62, text_width(cr, tail, size), 1.5)
                cr.fill()


def _captions(cr, lines: list, cx: float, top: float, size: float) -> None:
    """Centred caption lines with a dark edge, readable over any game."""
    for i, line in enumerate(lines):
        cy = top + size * 1.35 * i
        last = i == len(lines) - 1
        for dx, dy in ((0, 1.5), (1, 1), (-1, 1)):
            _label(cr, line, cx + dx, cy + dy, size, (0, 0, 0, 0.55), bold=True, centre=True)
        _label(cr, line, cx, cy, size, (1, 1, 1, 1 if last else 0.78), bold=True, centre=True)


def _shimmer_lines(cr, lines: list, x: Optional[float], top: float, size: float, phase: float,
                   centre: Optional[float] = None) -> None:
    """The words while they're being typed: a light sweeping across them."""
    import cairo
    for i, line in enumerate(lines):
        cy = top + size * 1.4 * i
        _font(cr, size, bold=centre is not None)
        tw = cr.text_extents(line).x_advance
        left = centre - tw / 2 if centre is not None else x
        sweep = left - tw + (phase * 1.2 % 1) * tw * 3
        grad = cairo.LinearGradient(sweep, 0, sweep + tw, 0)
        grad.add_color_stop_rgba(0, 1, 1, 1, 0.55)
        grad.add_color_stop_rgba(0.5, 1, 1, 1, 1)
        grad.add_color_stop_rgba(1, 1, 1, 1, 0.55)
        ascent, descent = cr.font_extents()[:2]
        cr.set_source(grad)
        cr.move_to(left, cy + (ascent - descent) / 2)
        cr.show_text(line)


def _chip(cr, cx: float, cy: float, text: str, dot: tuple, pulse: float) -> None:
    tw = text_width(cr, text, 11)
    cw = tw + 30
    cr.set_source_rgba(0, 0, 0, 0.55)
    _rounded(cr, cx - cw / 2, cy - 11, cw, 22, 11)
    cr.fill()
    cr.set_source_rgba(*dot, pulse)
    cr.arc(cx - cw / 2 + 13, cy, 3.5, 0, 2 * math.pi)
    cr.fill()
    _label(cr, text, cx - cw / 2 + 22, cy, 11, (1, 1, 1, 0.95))


def _clock(seconds: float) -> str:
    s = int(max(0, seconds))
    return "{}:{:02d}".format(s // 60, s % 60)
