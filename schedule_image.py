"""Render schedule cards at the approved resolution before platform scaling."""
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


BACKGROUND = "#121923"
ON, OFF = "#00ad5c", "#fe5a54"
MUTED = "#b9c2cd"
ACCENT = "#ff514b"
S = 2  # Supersample rounded corners and line icons.


def lettering(image, text, x, baseline, size, color, width=None, *, heavy=False, center=False):
    weight = "ExtraBold" if heavy else "SemiBold"
    path = Path(__file__).with_name("fonts") / f"Montserrat-{weight}.ttf"
    font = ImageFont.truetype(str(path), size * S)
    left, top, right, bottom = font.getbbox(text, anchor="ls")
    mask = Image.new("L", (right-left, bottom-top))
    ImageDraw.Draw(mask).text((-left, -top), text, font=font, anchor="ls", fill=255)
    mask = mask.crop(mask.getbbox())
    if width is None:
        width = round(mask.width / S)
    mask = mask.resize((width*S, mask.height), Image.Resampling.LANCZOS)
    image.paste(color, (x*S - (width if center else 0), baseline*S+top), mask)


def icon(draw, restore, total_only=False):
    def stroke(points, color, width=9):
        coords = [(x*S, y*S) for x, y in points]
        draw.line(coords, fill=color, width=width*S, joint="curve")
        r = width*S//2
        for x, y in coords:
            draw.ellipse((x-r, y-r, x+r, y+r), fill=color)

    if not total_only:
        color = ON if restore else ACCENT
        draw.ellipse((174*S, 410*S, 268*S, 500*S), outline=color, width=9*S)
        stroke([(221, 398), (221, 413)], color, 10)
        stroke([(209, 398), (235, 398)], color)
        stroke([(221, 435), (221, 455), (235, 466)], color, 8)
    stroke([(1251, 398), (1203, 462), (1234, 462), (1223, 508),
            (1280, 441), (1250, 441), (1251, 398)], ACCENT)
    stroke([(1197, 404), (1286, 495)], BACKGROUND, 22)
    stroke([(1197, 404), (1286, 495)], ACCENT)


def render_day(slots, info):
    if len(slots) != 48 or any(v not in (0, 1) for v in slots):
        raise RuntimeError("Некоректні інтервали для зображення")

    image = Image.new("RGB", (2172*S, 724*S), BACKGROUND)
    draw = ImageDraw.Draw(image)
    mask = Image.new("L", (68*S, 104*S))
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, mask.width-1, mask.height-1), 14*S, fill=255)
    colors = (ON, OFF)
    hour_font = ImageFont.truetype(str(Path(__file__).with_name("fonts") / "Montserrat-SemiBold.ttf"), 40 * S)
    for hour in range(24):
        x = round(167 + hour * 1768 / 23)
        first, second = slots[2*hour:2*hour+2]
        cell = Image.new("RGB", mask.size, colors[first])
        cell.paste(colors[second], (34*S, 0, mask.width, mask.height))
        image.paste(cell, (x*S, 156*S), mask)
        # Keep native glyph widths so narrow pairs such as 11 are never stretched.
        draw.text(((x+34)*S, 310*S), f"{hour:02d}", font=hour_font, fill=MUTED, anchor="ms")

    if info:
        total_only = len(info) == 1 and info[0][0] == "total"
        icon(draw, any(kind == "restore" for kind, _, _ in info), total_only)
        for kind, label, value in info:
            total = kind == "total"
            x = 1364 if total else 332
            if kind == "restore":
                label = "До увімкнення:"
            lettering(image, label.strip(), x, 429, 67, MUTED,
                      {"total": 643, "restore": 524, "off": 567}[kind])
            lettering(image, value, x+4, 523, 88, "white", heavy=True)
        if total_only:
            # Center the full icon and label together, preserving their spacing.
            block = image.crop((1180*S, 350*S, 2020*S, 560*S))
            image.paste(BACKGROUND, (1180*S, 350*S, 2020*S, 560*S))
            image.paste(block, (666*S, 350*S))
    else:
        lettering(image, "До кінця доби відключення не заплановані.",
                  1086, 468, 67, MUTED, 1470, center=True)
    return image


def render_pair(rows):
    canvas = Image.new("RGB", (2172*S, 1240*S), BACKGROUND)
    draw = ImageDraw.Draw(canvas)
    draw.line((167*S, 620*S, 2003*S, 620*S), fill="#405365", width=3*S)
    for index, (day, values, details) in enumerate(rows):
        y = index * 620
        lettering(canvas, f"{day:%d.%m.%y}", 167, y+105, 60, "#e1e7ed", 270)
        section = render_day(values, details).crop((0, 130*S, 2172*S, 570*S))
        canvas.paste(section, (0, (y+130)*S))
    return canvas


def encode(image, *, viber):
    # Keep the approved intermediate resolution and the same two resampling steps.
    single = image.height == 724 * S
    image = image.resize((image.width // S, image.height // S), Image.Resampling.LANCZOS)
    if viber:
        # Only the blank side margins of the 2172 px original are removed.
        image = image.crop((164, 0, 2009, image.height))
        width, height = 1130, 550 if single else 875
    else:
        width, height = 1200, 400 if single else 688
    content = image.resize((width, round(image.height * width / image.width)), Image.Resampling.LANCZOS)
    canvas = Image.new("RGB", (1200, height), BACKGROUND)
    canvas.paste(content, ((1200 - width) // 2, (height - content.height) // 2))
    output = BytesIO()
    if viber:
        canvas.save(output, format="JPEG", quality=95)
    else:
        canvas.save(output, format="PNG")
    return output.getvalue()
