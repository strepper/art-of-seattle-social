#!/usr/bin/env python3
"""Render an Art of Seattle 1080x1350 Instagram text card from structured JSON."""
import json
import sys
from datetime import date
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont

PAPER = "#f2efe6"
INK = "#181815"
BLUE = "#2038d0"
CORAL = "#f0523d"
W, H = 1080, 1350


def font(size, bold=False):
    paths = [
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf" if bold else "/System/Library/Fonts/Supplemental/Arial.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
    for p in paths:
        if Path(p).exists():
            return ImageFont.truetype(p, size)
    raise RuntimeError(f"No usable font found for size {size}; install Arial or DejaVu Sans")


def wrap(draw, text, fnt, max_width):
    words, lines, line = text.split(), [], ""
    for word in words:
        candidate = f"{line} {word}".strip()
        if draw.textbbox((0, 0), candidate, font=fnt)[2] <= max_width:
            line = candidate
        else:
            if line:
                lines.append(line)
            line = word
    if line:
        lines.append(line)
    return lines


def measured_width(draw, text, fnt):
    box = draw.textbbox((0, 0), text, font=fnt)
    return box[2] - box[0]


def require_date(value, field):
    if not isinstance(value, str):
        raise ValueError(f"{field} must be an ISO date (YYYY-MM-DD)")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{field} must be an ISO date (YYYY-MM-DD)") from exc


def validate(data):
    required = ("account", "post_date", "event_date", "eyebrow", "title", "subtitle", "details", "footer", "caption", "alt_text")
    missing = [key for key in required if not data.get(key)]
    if missing:
        raise ValueError("Missing required field(s): " + ", ".join(missing))
    if data["account"] != "@artofseattleguide":
        raise ValueError("account must be exactly @artofseattleguide")
    post_date = require_date(data["post_date"], "post_date")
    start = require_date(data.get("event_start_date", data["event_date"]), "event_start_date")
    end = require_date(data.get("event_end_date", data["event_date"]), "event_end_date")
    if end < start:
        raise ValueError("event_end_date must be on or after event_start_date")
    if end < post_date:
        raise ValueError(f"event ended on {end.isoformat()}, before post_date {post_date.isoformat()}")
    if not isinstance(data["details"], list) or not data["details"] or any(not isinstance(x, str) or not x.strip() for x in data["details"]):
        raise ValueError("details must be a non-empty list of non-empty strings")


def main(src, dst):
    data = json.loads(Path(src).read_text())
    validate(data)
    im = Image.new("RGB", (W, H), PAPER)
    d = ImageDraw.Draw(im)
    d.rectangle((0, 0, W, 25), fill=BLUE)
    # Brand mark and wordmark echo the approved first-post treatment.
    d.rectangle((76, 87, 177, 188), fill=BLUE)
    mark_font_path = "/System/Library/Fonts/Supplemental/Times New Roman.ttf"
    mark_font = ImageFont.truetype(mark_font_path, 84) if Path(mark_font_path).exists() else font(72)
    d.text((101, 91), "A", font=mark_font, fill="white")
    wordmark_font = font(47, True)
    if measured_width(d, "Art of Seattle", wordmark_font) > 800:
        raise ValueError("wordmark exceeds its card area")
    d.text((202, 110), "Art of Seattle", font=wordmark_font, fill=INK)
    eyebrow_font = font(29, True)
    if measured_width(d, data["eyebrow"], eyebrow_font) > 920:
        raise ValueError("eyebrow text overflows its card area")
    d.text((80, 246), data["eyebrow"], font=eyebrow_font, fill=CORAL)
    title_lines = data["title"].split("\n")
    y = 310
    titlefont = font(96, True)
    for line in title_lines:
        if not line.strip() or measured_width(d, line, titlefont) > 924:
            raise ValueError("title text is empty or overflows its card area")
        d.text((78, y), line, font=titlefont, fill=INK)
        y += 112
    subtitle_font = font(39, True)
    if measured_width(d, data["subtitle"], subtitle_font) > 864:
        raise ValueError("subtitle text overflows its blue band")
    band_top = y + 3
    band_bottom = y + 115
    if band_bottom > 690:
        raise ValueError("title and subtitle leave insufficient room for event details")
    d.rounded_rectangle((78, band_top, 1002, band_bottom), radius=18, fill=BLUE)
    d.text((108, y + 26), data["subtitle"], font=subtitle_font, fill="white")
    y += 164
    bodyfont = font(31)
    footer_top = 1200
    body_bottom = y
    for item in data["details"]:
        lines = wrap(d, item, bodyfont, 867)
        if any(measured_width(d, line, bodyfont) > 867 for line in lines):
            raise ValueError("a detail line overflows its card area")
        d.ellipse((82, y + 12, 101, y + 31), fill=CORAL)
        for j, line in enumerate(lines):
            d.text((126, y + j * 43), line, font=bodyfont, fill=INK)
        y += max(72, len(lines) * 43 + 22)
        body_bottom = y - 22
        if body_bottom > footer_top - 35:
            raise ValueError("event details collide with the footer band")
    footer_font = font(34, True)
    site_font = font(28, True)
    if measured_width(d, data["footer"], footer_font) > 926:
        raise ValueError("footer text overflows its card area")
    if measured_width(d, "artofseattle.com", site_font) > 926:
        raise ValueError("website footer text overflows its card area")
    # Bottom blue band carries the address; all remaining copy lives in caption/alt JSON.
    d.rectangle((0, footer_top, W, H), fill=BLUE)
    d.text((77, 1235), data["footer"], font=footer_font, fill="white")
    d.text((77, 1290), "artofseattle.com", font=site_font, fill="white")
    im.save(dst, format="PNG", optimize=True)

if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit("Usage: render_card.py input.json output.png")
    main(sys.argv[1], sys.argv[2])
