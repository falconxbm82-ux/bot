"""Локальный рендер PNG. Личные данные не передаются внешним сервисам."""
from io import BytesIO

from PIL import Image, ImageDraw, ImageFont

NAVY = "#153149"
TEAL = "#007A76"
MUTED = "#496274"
PAPER = "#F2F6F7"
WIDTH = 940


def font(size, bold=False):
    for name in (("DejaVuSans-Bold.ttf", "arialbd.ttf") if bold else
                 ("DejaVuSans.ttf", "arial.ttf")):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    raise OSError("Требуется шрифт с поддержкой кириллицы")


def png(image):
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def canvas(title, height):
    image = Image.new("RGB", (WIDTH, height), PAPER)
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, WIDTH, 136), fill=NAVY)
    draw.rounded_rectangle((38, 22, 92, 56), radius=7, fill=TEAL)
    draw.text((47, 24), "DB", font=font(22, True), fill="white")
    draw.text((106, 25), "DOCKBOT", font=font(21, True), fill="white")
    draw.text((38, 70), title, font=font(40, True), fill="white")
    return image, draw


def wrapped(text, face, width):
    """Переносим по ширине в пикселях, включая длинные слова без пробелов."""
    lines = []
    line = ""
    for word in text.split():
        trial = f"{line} {word}".strip()
        if face.getlength(trial) <= width:
            line = trial
            continue
        if line:
            lines.append(line)
        line = ""
        for char in word:
            if line and face.getlength(line + char) > width:
                lines.append(line)
                line = ""
            line += char
    return lines + [line]
