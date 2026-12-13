"""Offline PNGs. Every mark and label uses a published report series value."""

from __future__ import annotations

import io
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from .report_view import number

COLORS = {"low": "#9b6043", "base": "#087a76", "high": "#345db4"}
INK = "#142f45"
FONTS = [
    Path("C:/Windows/Fonts/msyh.ttc"),
    Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
    Path("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc"),
]


def font_path() -> Path:
    for path in FONTS:
        if path.is_file():
            return path
    raise RuntimeError("chinese_font_missing")


def draw(panel: dict) -> bytes:
    series = panel["series"]
    ref = panel.get("reference")
    dots = panel["key"] == "scenario"
    path = str(font_path())
    font = ImageFont.truetype(path, 39)
    small = ImageFont.truetype(path, 32)
    pitch = 87 if dots else 63
    top = 95 if ref is not None else 28
    image = Image.new("RGB", (1400, top + len(series) * pitch + 30), "#f4f8fa")
    canvas = ImageDraw.Draw(image)
    values = [row[1] for row in series]
    segments = [(0, v) for v in values]
    if panel.get("waterfall"):
        balance = 0
        for index, value in enumerate(values[:-1]):
            segments[index] = (balance, balance + value)
            balance += value
        values = [v for pair in segments for v in pair]
    if ref is not None:
        values.append(ref)
    low, high = min(0, *values), max(0, *values)
    left, right = 390, 1140

    def position(v):
        return left + (right - left) * (v - low) / (high - low or 1)

    origin = position(0)
    if ref is not None:
        x = position(ref)
        caption = (
            "情景 " + panel["title"].split("·")[-1].strip() if dots else "回报率对照"
        )
        canvas.text(
            (34, 45), caption + " · " + panel["unit"], font=small, fill=INK, anchor="lm"
        )
        canvas.text((x, 45), "市价 " + number(ref), font=small, fill=INK, anchor="mm")
    canvas.line((origin, top, origin, image.height - 30), fill="#91aab9", width=3)
    for i, row in enumerate(series):
        label, value = row[:2]
        key = row[2] if len(row) > 2 else ""
        color = COLORS.get(key, "#087a76" if value >= 0 else "#9b6043")
        y = top + pitch * (i + 0.5)
        begin, end = segments[i]
        origin, x = position(begin), position(end)
        label = str(label)
        label = label[:48]
        while font.getlength(label) > 335:
            label = label[:-2] + "…"
        canvas.text((34, y), label, font=font, fill=INK, anchor="lm")
        canvas.line((left, y, right, y), fill="#d6e3e8", width=3)
        if dots:
            if key == "low":
                canvas.rectangle((x - 14, y - 14, x + 14, y + 14), fill=color)
            elif key == "high":
                canvas.polygon(
                    [(x, y - 20), (x + 19, y), (x, y + 20), (x - 19, y)], fill=color
                )
            else:
                canvas.ellipse((x - 17, y - 17, x + 17, y + 17), fill=color)
        elif x != origin:
            canvas.rounded_rectangle(
                (min(origin, x), y - 12, max(origin, x), y + 12), radius=5, fill=color
            )
        text = number(value, panel.get("percent", False))
        text_font = font if font.getlength(text) < 210 else small
        canvas.text((1360, y), text, font=text_font, fill=color, anchor="rm")
    if ref is not None:
        x = position(ref)
        for y in range(top - 12, image.height - 24, 22):
            canvas.line((x, y, x, y + 11), fill=INK, width=4)
    buf = io.BytesIO()
    image.save(buf, "PNG")
    return buf.getvalue()
