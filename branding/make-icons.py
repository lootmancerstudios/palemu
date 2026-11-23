#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Draw Palemu's icon, and export the sizes the app and a website use.

Three screens fanned from one point, in pink, violet and cyan. On the white tile (the app icon)
the screens mix where they cross, as inks do; on the dark tile (dark places: a website header) they
lie over each other, translucent. Overlaps are drawn as shapes of their own in their mixed colour,
rather than with blend modes, so every renderer (librsvg, browsers, icon caches) shows the same.

  python3 branding/make-icons.py      # needs rsvg-convert, and ImageMagick for favicon.ico

Writes branding/palemu.svg, palemu-dark.svg and palemu-mark.svg (the screens alone), the app's
icons under data/icons/hicolor, and a favicon set under branding/web.
"""
import os
import shutil
import subprocess

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
PINK, VIOLET, CYAN = "#FF2E88", "#7B5CFF", "#00C2FF"
CARD = 'x="35" y="18" width="50" height="80" rx="11"'
FAN = {"pink": "rotate(-24 60 112)", "violet": "", "cyan": "rotate(24 60 112)"}
WHITE_TILE = '<rect x="1" y="1" width="118" height="118" rx="26" fill="#FFFFFF" stroke="#D9D9E3" stroke-width="2"/>'
DARK_TILE = '<rect width="120" height="120" rx="26" fill="#0E0E1A"/>'
DARK_ALPHA = {"violet": 0.85, "cyan": 0.82}     # on the dark tile: how much a screen hides what's below
APP_SIZES = (16, 22, 24, 32, 48, 64, 128, 256, 512)
WEB_SIZES = (16, 32, 48, 180, 192, 512)         # favicons, Apple touch icon, web manifest


def rgb(c: str) -> list:
    return [int(c[i:i + 2], 16) for i in (1, 3, 5)]


def hexc(v) -> str:
    return "#{:02X}{:02X}{:02X}".format(*[round(x) for x in v])


def multiply(*colours: str) -> str:
    out = [255.0, 255.0, 255.0]
    for c in colours:
        out = [o * x / 255 for o, x in zip(out, rgb(c))]
    return hexc(out)


def over(top: str, alpha: float, below) -> list:
    below = rgb(below) if isinstance(below, str) else below
    return [alpha * t + (1 - alpha) * b for t, b in zip(rgb(top), below)]


def overlaps(dark: bool) -> dict:
    """The colour of each region where screens cross."""
    if not dark:
        return {"pv": multiply(PINK, VIOLET), "pc": multiply(PINK, CYAN),
                "vc": multiply(VIOLET, CYAN), "pvc": multiply(PINK, VIOLET, CYAN)}
    pv = over(VIOLET, DARK_ALPHA["violet"], PINK)
    return {"pv": hexc(pv), "pc": hexc(over(CYAN, DARK_ALPHA["cyan"], PINK)),
            "vc": hexc(over(CYAN, DARK_ALPHA["cyan"], VIOLET)), "pvc": hexc(over(CYAN, DARK_ALPHA["cyan"], pv))}


def card(screen: str, fill: str) -> str:
    t = ' transform="{}"'.format(FAN[screen]) if FAN[screen] else ""
    return '<rect {}{} fill="{}"/>'.format(CARD, t, fill)


def clip(screen: str) -> str:
    t = ' transform="{}"'.format(FAN[screen]) if FAN[screen] else ""
    return '<clipPath id="{}"><rect {}{}/></clipPath>'.format(screen, CARD, t)


def inside(screens: list, shape: str) -> str:
    for s in screens:
        shape = '<g clip-path="url(#{})">{}</g>'.format(s, shape)
    return shape


def icon(tile: str, dark: bool, view: str = "0 0 120 120") -> str:
    o = overlaps(dark)
    body = (card("pink", PINK) + card("violet", VIOLET) + card("cyan", CYAN)
            + inside(["violet"], card("pink", o["pv"]))
            + inside(["pink"], card("cyan", o["pc"]))
            + inside(["violet"], card("cyan", o["vc"]))
            + inside(["violet", "pink"], card("cyan", o["pvc"])))
    return ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="{}" width="120" height="120">'
            '<title>Palemu</title><defs>{}</defs>{}{}</svg>\n').format(view, clip("pink") + clip("violet"), tile, body)


def render(svg: str, size: int, out: str) -> None:
    os.makedirs(os.path.dirname(out), exist_ok=True)
    subprocess.run(["rsvg-convert", "-w", str(size), "-h", str(size), svg, "-o", out], check=True)


def main() -> None:
    files = {"palemu.svg": icon(WHITE_TILE, False), "palemu-dark.svg": icon(DARK_TILE, True),
             "palemu-mark.svg": icon("", False, view="8 6 104 108")}
    for name, text in files.items():
        with open(os.path.join(HERE, name), "w") as f:
            f.write(text)
    hicolor = os.path.join(ROOT, "data", "icons", "hicolor")
    os.makedirs(os.path.join(hicolor, "scalable", "apps"), exist_ok=True)
    shutil.copy(os.path.join(HERE, "palemu.svg"), os.path.join(hicolor, "scalable", "apps", "palemu.svg"))
    for n in APP_SIZES:
        render(os.path.join(HERE, "palemu.svg"), n, os.path.join(hicolor, "{0}x{0}".format(n), "apps", "palemu.png"))
    web = os.path.join(HERE, "web")
    for n in WEB_SIZES:
        render(os.path.join(HERE, "palemu.svg"), n, os.path.join(web, "palemu-{}.png".format(n)))
    shutil.copy(os.path.join(HERE, "palemu.svg"), os.path.join(web, "favicon.svg"))
    subprocess.run(["magick"] + [os.path.join(web, "palemu-{}.png".format(n)) for n in (16, 32, 48)]
                   + [os.path.join(web, "favicon.ico")], check=True)


if __name__ == "__main__":
    main()
