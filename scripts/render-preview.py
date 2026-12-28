#!/usr/bin/env python3
"""Render the README and marketplace images from the plugin's real UI.

scripts/preview/shell.qml shows the real widget on a made-up desktop (a
stock theme's wallpaper under a stand-in for the Omarchy bar) with a
fictional machine, and grabs it. Nothing reads this computer's processes,
addresses or drives. Each run uses a stock Omarchy theme, generated with
Omarchy's own templates into a throwaway HOME, so the images never show
the theme in use here; fonts and bar settings still come from ~/.config.

Quickshell is scaled to draw at exactly 3x (or 2x) device pixels, so the
bar's pixel-snapped graphs come out as they look on a real display at that
scale, with nothing resampled. It needs a running Wayland session, since
the desktop is a layer-shell surface: it is on screen for a few seconds.

    preview.png        the bar on a desktop, with the CPU panel open. The
                       marketplace card shows only a band from the middle,
                       about 2.7 times as wide as it is tall, so the bar
                       sits in that band, below a title.
    preview-bar.png    the readouts alone in several themes, enlarged.
    preview-pages.png  four more panel pages side by side.

    scripts/render-preview.py [--only hero|bar|pages]... [--keep DIR]
"""

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

from PIL import Image, ImageDraw, ImageFilter, ImageFont


ROOT = Path(__file__).resolve().parent.parent
OMARCHY = Path(os.environ.get("OMARCHY_PATH", "/usr/share/omarchy"))
SHELL = OMARCHY / "shell"
THEMES = OMARCHY / "themes"

HERO_THEME, HERO_WALLPAPER = "tokyo-night", "1-winding-road.webp"
PAGES_THEME = "tokyo-night"
BAR_THEMES = ["tokyo-night", "ristretto", "gruvbox", "catppuccin-latte"]
PAGES = ["memory", "disks", "network", "sensors"]


def monitor_scale():
    monitors = json.loads(subprocess.check_output(["hyprctl", "monitors", "-j"]))
    focused = next((m for m in monitors if m.get("focused")), monitors[0])
    return float(focused["scale"])


def theme_colors(theme):
    colors = {}
    for line in (THEMES / theme / "colors.toml").read_text().splitlines():
        m = re.match(r'\s*([a-z_]+)\s*=\s*"(#[0-9A-Fa-f]{6})"', line)
        if m:
            colors[m.group(1)] = m.group(2)
    return colors


def fake_home(work, theme):
    """A HOME whose current theme is a stock one, rendered from templates."""
    home = Path(tempfile.mkdtemp(prefix=f"home-{theme}.", dir=work))
    state = home / ".local/state/omarchy/current"
    (state / "next-theme").mkdir(parents=True)
    (home / ".config").symlink_to(Path.home() / ".config")
    (home / ".local/share").symlink_to(Path.home() / ".local/share")
    for name in ("colors.toml", "shell.toml"):
        if (THEMES / theme / name).exists():
            shutil.copy(THEMES / theme / name, state / "next-theme" / name)
    subprocess.run([str(OMARCHY / "bin/omarchy-theme-set-templates")], check=True,
                   env=dict(os.environ, HOME=str(home), OMARCHY_PATH=str(OMARCHY)))
    if (THEMES / theme / "shell.toml").exists():
        shutil.copy(THEMES / theme / "shell.toml", state / "next-theme/shell.toml")
    (state / "next-theme").rename(state / "theme")
    return home


def run(work, theme, scale, shots, wallpaper=None):
    """Runs the harness once; returns its output directory and geometries."""
    home = fake_home(work, theme)
    cfg = Path(tempfile.mkdtemp(prefix=f"cfg-{theme}-{scale}x.", dir=work))
    (cfg / "Commons").symlink_to(SHELL / "Commons")
    (cfg / "Ui").symlink_to(SHELL / "Ui")
    (cfg / "plugin").symlink_to(ROOT)
    (cfg / "shell.qml").write_text((ROOT / "scripts/preview/shell.qml").read_text())
    out = cfg / "out"
    out.mkdir()
    env = dict(os.environ, HOME=str(home), OMASTATS_PREVIEW_OUT=str(out),
               OMASTATS_PREVIEW_SHOTS=",".join(shots),
               OMASTATS_PREVIEW_WALLPAPER=str(wallpaper or ""),
               QT_SCALE_FACTOR=f"{scale / monitor_scale():.6f}")
    log = subprocess.run(["timeout", "90s", "quickshell", "-p", str(cfg), "--no-color"],
                         env=env, capture_output=True, text=True)
    text = log.stdout + log.stderr
    # A script error in the plugin is a bug even when an image comes out.
    errors = [line for line in text.splitlines()
              if re.search(r"TypeError|ReferenceError|SyntaxError|is not a function|is not defined|not attached to a window|Unable to assign", line)]
    if errors:
        sys.exit("QML errors while rendering:\n" + "\n".join(errors))
    geometry = {}
    for line in text.splitlines():
        if "OMASTATS-GEOMETRY " in line:
            data = json.loads(line.split("OMASTATS-GEOMETRY ", 1)[1])
            geometry[data["name"]] = data
    for shot in shots:
        kind, tab = shot.split(":")
        name = "bar" if kind == "bar" else f"{kind}-{tab}"
        if not (out / f"{name}.png").exists():
            sys.exit(f"missing {name}.png\n{text}")
    return out, geometry


def font(size, weight="Regular"):
    for family in (f"IBM Plex Sans:style={weight}", f"sans:style={weight}"):
        path = subprocess.check_output(["fc-match", "-f", "%{file}", family], text=True)
        if path:
            return ImageFont.truetype(path, size)


def rgb(hex_):
    return tuple(int(hex_[i:i + 2], 16) for i in (1, 3, 5))


def rounded(image, radius, corners=(True, True, True, True)):
    """Rounds the chosen corners: top left, top right, bottom left, bottom right."""
    w, h = image.size
    big = 4  # drawn large and scaled down, for a smooth edge
    mask = Image.new("L", (w * big, h * big), 255)
    draw = ImageDraw.Draw(mask)
    r = radius * big
    spots = ((0, 0), (w * big - r, 0), (0, h * big - r), (w * big - r, h * big - r))
    for on, (x, y), (cx, cy) in zip(corners, spots, ((r, r), (0, r), (r, 0), (0, 0))):
        if on:
            draw.rectangle((x, y, x + r, y + r), fill=0)
            draw.ellipse((x + cx - r, y + cy - r, x + cx + r, y + cy + r), fill=255)
    image = image.convert("RGBA")
    image.putalpha(mask.resize((w, h), Image.LANCZOS))
    return image


def shadow(canvas, box, radius, blur, opacity):
    layer = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    ImageDraw.Draw(layer).rounded_rectangle(box, radius, fill=(0, 0, 0, int(255 * opacity)))
    canvas.alpha_composite(layer.filter(ImageFilter.GaussianBlur(blur)))


def hero(work):
    """The bar on a desktop, the CPU panel open beneath it, under a title."""
    wallpaper = THEMES / HERO_THEME / "backgrounds" / HERO_WALLPAPER
    out, geometry = run(work, HERO_THEME, 3, ["desktop:cpu"], wallpaper)
    g = geometry["desktop-cpu"]
    s = 3
    desk = Image.open(out / "desktop-cpu.png").convert("RGBA")
    card = Image.open(out / "desktop-cpu-card.png").convert("RGBA")
    desk.alpha_composite(card, (round(g["card"]["x"] * s), round(g["card"]["y"] * s)))

    # Fit the frame to the desktop capture so 1920-wide screens render a
    # complete view instead of padding with black.
    left, top = 180, 360
    viewW = min(2560 - left, desk.width)
    viewH = min(1600 - top, desk.height)
    W, H = left + viewW, top + viewH
    colors = theme_colors(HERO_THEME)
    canvas = Image.open(wallpaper).convert("RGB")
    scale = max(W / canvas.width, H / canvas.height)
    canvas = canvas.resize((round(canvas.width * scale), round(canvas.height * scale)), Image.LANCZOS)
    canvas = canvas.crop(((canvas.width - W) // 2, (canvas.height - H) // 2, (canvas.width - W) // 2 + W, (canvas.height - H) // 2 + H))
    canvas = canvas.filter(ImageFilter.GaussianBlur(40))
    canvas = Image.blend(canvas, Image.new("RGB", (W, H), rgb(colors["background"])), 0.72).convert("RGBA")

    # The screen's top right corner: the right part of the bar and the panel.
    view = desk.crop((desk.width - viewW, 0, desk.width, viewH))
    view = rounded(view, 30, (True, False, False, False))
    shadow(canvas, (left, top, W + 60, H + 60), 30, 36, 0.55)
    canvas.alpha_composite(view, (left, top))

    draw = ImageDraw.Draw(canvas)
    draw.text((left, 118), "OmaStats", font=font(92, "SemiBold"), fill=rgb(colors["foreground"]))
    draw.text((left + 4, 236), "Live system stats in the Omarchy bar, a click away from the details.",
              font=font(40), fill=rgb(colors["foreground"]) + (170,))
    return canvas.convert("RGB")


def bar_strip(work):
    """The readouts alone in several themes, each on its bar, enlarged."""
    rows = []
    for theme in BAR_THEMES:
        out, _ = run(work, theme, 3, ["bar:-"])
        rows.append((theme, Image.open(out / "bar.png").convert("RGBA"), theme_colors(theme)))
    zoom, pad, gap, label_h = 2, 64, 36, 60
    width = max(r[1].width for r in rows) * zoom + 2 * pad
    height = pad + sum(label_h + r[1].height * zoom + 2 * 18 for r in rows) + gap * (len(rows) - 1) + pad
    base = rgb(theme_colors(HERO_THEME)["background"])
    canvas = Image.new("RGBA", (width, height), tuple(max(0, c - 8) for c in base) + (255,))
    draw = ImageDraw.Draw(canvas)
    label = font(30)
    y = pad
    for theme, image, colors in rows:
        draw.text((pad, y), theme.replace("-", " ").title(), font=label, fill=rgb(theme_colors(HERO_THEME)["foreground"]) + (190,))
        y += label_h
        big = image.resize((image.width * zoom, image.height * zoom), Image.NEAREST)
        bar = Image.new("RGBA", (width - 2 * pad, big.height + 36), rgb(colors["background"]) + (255,))
        bar.alpha_composite(big, (bar.width - big.width - 24, 18))
        canvas.alpha_composite(rounded(bar, 14), (pad, y))
        y += bar.height + gap
    return canvas.convert("RGB")


def pages(work):
    out, _ = run(work, PAGES_THEME, 2, [f"page:{p}" for p in PAGES])
    cards = [Image.open(out / f"page-{p}.png").convert("RGBA") for p in PAGES]
    colors = theme_colors(PAGES_THEME)
    pad, gap, head = 110, 70, 230
    W = pad * 2 + sum(c.width for c in cards) + gap * (len(cards) - 1)
    H = head + max(c.height for c in cards) + pad
    canvas = Image.new("RGBA", (W, H), tuple(max(0, c - 8) for c in rgb(colors["background"])) + (255,))
    draw = ImageDraw.Draw(canvas)
    draw.text((pad, 86), "One panel, one tab per module. Every page is live, every section can be switched off.",
              font=font(46), fill=rgb(colors["foreground"]) + (210,))
    x = pad
    for c in cards:
        shadow(canvas, (x, head, x + c.width, head + c.height), 24, 30, 0.5)
        canvas.alpha_composite(c, (x, head))
        x += c.width + gap
    return canvas.convert("RGB")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--keep", help="keep the work directory here")
    parser.add_argument("--only", choices=["hero", "bar", "pages"], action="append")
    args = parser.parse_args()
    work = Path(tempfile.mkdtemp(prefix="omastats-preview."))
    try:
        jobs = {"hero": ("preview.png", hero), "bar": ("preview-bar.png", bar_strip), "pages": ("preview-pages.png", pages)}
        for key in args.only or jobs:
            name, make = jobs[key]
            image = make(work)
            image.save(ROOT / name, optimize=True)
            print(f"{name}: {image.width}x{image.height}")
    finally:
        if args.keep:
            shutil.copytree(work, args.keep, dirs_exist_ok=True, symlinks=True)
        shutil.rmtree(work)


if __name__ == "__main__":
    main()
