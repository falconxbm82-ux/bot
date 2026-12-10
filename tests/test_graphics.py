import io
import unittest
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from PIL import Image

from dockbot.bot.booking_card import deliver_card
from dockbot.services.cards import booking_png
from dockbot.services.charts import Report, bounds, chart_png


class GraphicsTests(unittest.IsolatedAsyncioTestCase):
    def test_calendar_boundaries(self):
        self.assertEqual(bounds("month", date(2024, 2, 29)), (date(2024, 2, 1), date(2024, 3, 1)))
        self.assertEqual(bounds("week", date(2025, 1, 1)), (date(2024, 12, 30), date(2025, 1, 6)))

    def test_readable_pngs_for_empty_and_populated_period(self):
        day = date(2026, 12, 1)
        for daily, statuses in [({}, {}), ({day: 3}, {"Завершено": 3})]:
            report = Report(*bounds("month", day), daily, statuses, "Мои заявки")
            with Image.open(io.BytesIO(chart_png(report))) as image:
                self.assertEqual(image.format, "PNG")
                image.verify()
        with Image.open(io.BytesIO(booking_png(8, "Дата: 01.12.2026\nАдрес: " + "Ж" * 300))) as image:
            self.assertGreater(image.height, 400)
            image.verify()

    async def test_card_image_failure_preserves_controls_and_text(self):
        message = AsyncMock()
        with patch("dockbot.bot.booking_card.card_text", return_value="Дата: 01.12.2026"), \
             patch("dockbot.bot.booking_card.queue_note", return_value=None), \
             patch("dockbot.bot.booking_card._warehouse_address", return_value="Склад"), \
             patch("dockbot.bot.booking_card.booking_png", side_effect=OSError("font")):
            await deliver_card(message, None, SimpleNamespace(id=42), None, None, "markup")
        message.answer.assert_awaited_once_with("Заявка № 42\nДата: 01.12.2026\nАдрес: Склад", reply_markup="markup")
