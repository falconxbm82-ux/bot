"""Два представления одного отчёта: PNG и текст."""
from dataclasses import dataclass
from datetime import date, timedelta

from .graphics import MUTED, NAVY, TEAL, WIDTH, canvas, font, png

PERIODS = {"day": "День", "week": "Неделя", "month": "Месяц"}


def bounds(period, today):
    if period == "day":
        return today, today + timedelta(days=1)
    if period == "week":
        first = today - timedelta(days=today.weekday())
        return first, first + timedelta(days=7)
    if period == "month":
        first = today.replace(day=1)
        return first, (first + timedelta(days=32)).replace(day=1)
    raise ValueError("Неизвестный период")


@dataclass
class Report:
    first: date
    end: date
    daily: dict
    statuses: dict
    scope: str

    @property
    def title(self):
        return f"{self.first:%d.%m.%Y} — {self.end - timedelta(days=1):%d.%m.%Y}"

    def text(self):
        lines = [self.scope, self.title, f"Всего заявок: {sum(self.daily.values())}"]
        lines.extend(f"{label}: {count}" for label, count in self.statuses.items())
        if self.daily:
            lines.append("По дням:")
            lines.extend(f"{day:%d.%m}: {count}" for day, count in sorted(self.daily.items()))
        return "\n".join(lines)


def chart_png(report):
    image, draw = canvas("Разгрузки по дате слота", 588 + 46 * len(report.statuses))
    draw.text((38, 154), report.title, font=font(30, True), fill=NAVY)
    draw.text((38, 204), f"{report.scope}  •  Всего: {sum(report.daily.values())}", font=font(24), fill=MUTED)
    days = (report.end - report.first).days
    step = (WIDTH - 96) / days
    peak = max(report.daily.values(), default=1)
    draw.line((48, 448, WIDTH-48, 448), fill=MUTED)
    peak_day = next((day for day in sorted(report.daily) if report.daily[day] == peak), None)
    for i in range(days):
        day = report.first + timedelta(days=i)
        count = report.daily.get(day, 0)
        x = 48 + (i + .5) * step
        half = min(36, step * .36)
        if count:
            top = 448 - 164 * count / peak
            draw.rectangle((x-half, top, x+half, 448), fill=TEAL)
            if days <= 7 or day == peak_day:
                draw.text((x, top-3), str(count), anchor="mb", font=font(18), fill=NAVY)
        if days <= 7 or i % 5 == 0:
            draw.text((x, 457), day.strftime("%d") if days > 7 else day.strftime("%d.%m"), anchor="mt", font=font(18), fill=MUTED)
    draw.text((38, 503), "Заявки по статусам" if report.statuses else "За этот период заявок нет", font=font(26, True), fill=NAVY)
    for i, (label, count) in enumerate(report.statuses.items()):
        y = 560 + 46*i
        draw.text((38, y-9), label, font=font(23), fill=NAVY)
        draw.rectangle((310, y, 310 + 460*count/max(report.statuses.values()), y+16), fill=TEAL)
        draw.text((WIDTH-48, y+5), str(count), anchor="rm", font=font(23, True), fill=NAVY)
    return png(image)
