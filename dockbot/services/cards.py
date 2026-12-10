"""Карточка использует те же данные и подписи, что и текстовая версия."""
from .graphics import MUTED, NAVY, TEAL, WIDTH, canvas, font, png, wrapped


def booking_png(number, description):
    body = font(27)
    heading = font(21, True)
    rows = []
    for line in description.splitlines():
        label, sep, value = line.partition(": ")
        rows.append((label if sep else "", wrapped(value if sep else line, body, WIDTH - 108)))
    height = 172 + sum((32 if label else 0) + len(lines) * 36 + 26 for label, lines in rows)
    image, draw = canvas(f"Заявка № {number}", height)
    y = 158
    for label, lines in rows:
        if label:
            draw.text((44, y), label, font=heading, fill=MUTED)
            y += 32
        for line in lines:
            draw.text((44, y), line, font=body, fill=TEAL if label == "Статус" else NAVY)
            y += 36
        y += 26
        draw.line((44, y-12, WIDTH-44, y-12), fill="#D6E0E2")
    return png(image)
