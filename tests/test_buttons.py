"""Нажатия «В меню» и «Изменить данные» у всех ролей, и устаревший callback."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from aiogram import Bot
from aiogram.fsm.storage.base import StorageKey
from aiogram.types import CallbackQuery, Chat, Message, Update, User
from sqlalchemy import create_engine

from dockbot.access import StaffMember
from dockbot.bot.app import build_dispatcher
from dockbot.bot.keyboard import button_labels
from dockbot.bot.staff import StaffFlow
from dockbot.bot.wizard import BookFlow
from dockbot.models import BookingStatus, StaffRole


class _Session:
    def __init__(self) -> None:
        self.calls = []

    async def __call__(self, bot, method, timeout=None):
        self.calls.append(method)
        if method.__api_method__ == "sendMessage":
            return Message(message_id=7, chat=Chat(id=method.chat_id, type="private"),
                           date=datetime.now(timezone.utc), text=method.text).as_(bot)
        return True

    async def close(self) -> None:
        return None


_ENGINE = create_engine("sqlite://")
_DP = build_dispatcher(_ENGINE)


class ButtonTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.engine = _ENGINE
        self.dp = _DP
        self.bot = Bot(token="123456789:AAHxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx")
        self.session = _Session()
        self.bot.session = self.session
        self.user = User(id=42, is_bot=False, first_name="Алексей")
        self.chat = Chat(id=42, type="private")
        self.message = Message(
            message_id=7,
            date=datetime.now(timezone.utc),
            chat=self.chat,
            from_user=self.user,
            text="шаг",
        )
        self._update_id = 1

    async def asyncTearDown(self) -> None:
        await self.bot.session.close()
        self.engine.dispose()

    async def test_booking_edits_same_message_after_text_and_callback(self):
        from unittest.mock import patch
        await self._feed_text("Записаться", None, {})
        data = await self.dp.storage.get_data(self._key())
        self.assertEqual(data["window_id"], 7)
        with patch("dockbot.bot.wizard.offered_cargos", return_value=[]):
            await self._feed("bk:veh:heavy", state=BookFlow.vehicle, stored=data)
        self.assertEqual([m.message_id for m in self.session.calls if m.__api_method__ == "editMessageText"], [7])
        await self._feed_text("А123ВС178", BookFlow.plate, data)
        self.assertEqual([m.message_id for m in self.session.calls if m.__api_method__ == "editMessageText"], [7])
        self.assertFalse(any(m.__api_method__ == "sendMessage" for m in self.session.calls))
        await self._feed("bk:veh:heavy", state=BookFlow.vehicle, stored={"window_id": 88})
        self.assertTrue(any(getattr(m, "show_alert", False) for m in self.session.calls))
        self.assertEqual(await self._state(), BookFlow.vehicle.state)

    async def test_chart_failure_returns_counts_and_period_buttons(self):
        from datetime import date
        from unittest.mock import patch
        from dockbot.services.charts import Report
        day = date(2026, 12, 1)
        report = Report(day, date(2026, 12, 2), {day: 2}, {"Завершено": 2}, "Мои заявки")
        with patch("dockbot.bot.reports.load_report", return_value=report), patch(
            "dockbot.bot.reports.chart_png", side_effect=OSError("font")
        ):
            await self._feed("chart:day")
        result = next(m for m in self.session.calls if m.__api_method__ == "sendMessage")
        self.assertIn("Всего заявок: 2", result.text)
        self.assertEqual(len(result.reply_markup.inline_keyboard[0]), 3)

    async def test_confirm_shows_card_and_preserves_pass(self):
        from datetime import timedelta
        from unittest.mock import patch
        from dockbot.booking import SlotChoice, Trip
        from zoneinfo import ZoneInfo
        start = datetime.now(timezone.utc) + timedelta(days=1)
        slot = SlotChoice(1, "1", "Ворота 1", start, start + timedelta(hours=1))
        trip = Trip(34, 1, "1", "Ворота 1", start, slot.end, "А123ВС178", "ГАЗ",
                    "Иванов Иван", "Паллеты", BookingStatus.booked, "demo", "123456", 42, 42)
        stored = dict(mode="create", gate_id=1, window_id=7, slot_ts=int(start.timestamp()),
                      date=start.date().isoformat(), plate=trip.plate, make=trip.make,
                      driver_name=trip.driver_name, cargo=trip.cargo_type, weight_kg=1000,
                      places=2, doc_name="demo.jpg", doc_result="match")
        zone = ZoneInfo("Europe/Moscow")
        with patch("dockbot.bot.wizard._slot_choices", return_value=([slot], zone)), \
             patch("dockbot.bot.wizard._phrase", return_value=""), \
             patch("dockbot.bot.wizard.window_rules", return_value="Правила"), \
             patch("dockbot.bot.wizard.load_zone", return_value=zone), \
             patch("dockbot.bot.booking_card._warehouse_address", return_value="Склад"), \
             patch("dockbot.bot.booking_card.queue_note", return_value=None), \
             patch("dockbot.bot.wizard.create_booking", return_value=trip) as create:
            stored["doc_file_id"] = "test-photo"
            await self._feed("bk:doc:match", state=BookFlow.document_check, stored=stored)
            summary = next(m for m in self.session.calls if m.__api_method__ == "editMessageText")
            self.assertEqual(summary.message_id, 7)
            self.assertIn("Проверьте запись", summary.text)
            create.assert_not_called()
            await self._feed("bk:ok", state=BookFlow.summary, stored=stored)
            create.assert_called_once()
            self.assertIsNone(await self._state())
            self.assertEqual({m.photo.filename for m in self._photos()}, {"pass.png", "booking-34.png"})

    async def test_menu_restores_each_role_keyboard(self) -> None:
        cases = (
            (None, "Записаться"),
            (StaffRole.security, "Сканировать QR"),
            (StaffRole.warehouse, "Монитор смены"),
            (StaffRole.admin, "Ворота"),
        )
        for role, expected in cases:
            with self.subTest(role=role):
                labels = await self._menu(role, state=BookFlow.summary.state)
                self.assertIn(expected, labels)
                self.assertIsNone(await self._state())

    async def test_menu_text_also_restores_the_keyboard(self) -> None:
        labels = await self._menu(StaffRole.security, as_message=True)
        self.assertIn("Сканировать QR", labels)
        self.assertNotIn("Записаться", labels)

    async def test_edit_restarts_plate_from_any_step(self) -> None:
        for state in (BookFlow.summary, BookFlow.plate, BookFlow.document):
            with self.subTest(state=state):
                sent = await self._press(
                    "bk:edit",
                    state=state,
                    data_store={"mode": "create", "slot_ts": 1, "date": "2026-11-15"},
                )
                self.assertTrue(any("Госномер" in item for item in sent))
                self.assertEqual(await self._state(), BookFlow.plate.state)

    async def test_stale_callback_still_says_the_button_expired(self) -> None:
        alerts = await self._alerts("old:button")
        self.assertEqual(alerts, ["Кнопка устарела"])
        alerts = await self._alerts("bk:edit")
        self.assertEqual(alerts, ["Кнопка устарела"])
        alerts = await self._alerts("bk:urgent:1")
        self.assertEqual(alerts, ["Кнопка устарела"])

    async def test_same_day_warning_comes_before_the_document(self) -> None:
        from unittest.mock import patch

        from dockbot.booking import DAY_TAKEN
        from dockbot.roster import NOT_LISTED

        stored = {
            "mode": "create",
            "date": "2026-11-15",
            "plate": "А100АА77",
            "cargo": "Паллеты",
            "weight_kg": 1000,
            "vehicle": "heavy",
        }
        with (
            patch("dockbot.bot.wizard.roster_problem", return_value=None),
            patch("dockbot.bot.wizard.pair_booked_on", return_value=True),
        ):
            texts = await self._feed_text("Иванов Иван Иванович", BookFlow.driver_name, stored)
        self.assertTrue(any(DAY_TAKEN in item for item in texts))
        self.assertFalse(any("Фото документа" in item for item in texts))
        self.assertEqual(await self._state(), BookFlow.plate.state)
        with (
            patch("dockbot.bot.wizard.roster_problem", return_value=NOT_LISTED),
            patch("dockbot.bot.wizard.pair_booked_on", return_value=False),
        ):
            texts = await self._feed_text("Иванов Иван Иванович", BookFlow.driver_name, stored)
        self.assertTrue(any(NOT_LISTED in item for item in texts))
        self.assertIn("\u0410123\u0412\u0421178", "\n".join(texts))
        self.assertEqual(await self._state(), BookFlow.plate.state)

    async def test_wrong_name_keeps_the_plate(self) -> None:
        from unittest.mock import patch

        from dockbot.roster import NAME_MISMATCH

        stored = {
            "mode": "create",
            "plate": "В200ВВ77",
            "cargo": "Паллеты",
            "weight_kg": 1000,
            "vehicle": "heavy",
        }
        with patch("dockbot.bot.wizard.roster_problem", return_value=NAME_MISMATCH):
            texts = await self._feed_text(
                "Сидоров Сидор Сидорович", BookFlow.driver_name, stored
            )
        self.assertTrue(any(NAME_MISMATCH in item for item in texts))
        self.assertEqual(await self._state(), BookFlow.driver_name.state)
        data = await self.dp.storage.get_data(self._key())
        self.assertEqual(data.get("plate"), "В200ВВ77")

    async def test_expired_pass_is_refused_for_the_driver_and_security(self) -> None:
        from datetime import timedelta
        from types import SimpleNamespace
        from unittest.mock import patch

        from dockbot.booking import Trip
        from dockbot.checkpoint import PassExpired
        from dockbot.present import PASS_EXPIRED

        end = datetime.now(timezone.utc) - timedelta(minutes=5)
        expired = SimpleNamespace(slot_end=end)
        with (
            patch("dockbot.bot.mine.list_live", return_value=[expired]),
            patch("dockbot.bot.mine.list_closed_today", return_value=[]),
        ):
            texts = await self._feed_text("Мой пропуск", None, {})
        self.assertTrue(any(PASS_EXPIRED in item for item in texts))
        self.assertFalse(self._photos())

        start = end - timedelta(hours=1)
        trip = Trip(
            id=1,
            gate_id=1,
            gate_code="1",
            gate_name="Ворота 1",
            slot_start=start,
            slot_end=end,
            plate="А100АА77",
            make="КАМАЗ",
            driver_name="Иванов Иван Иванович",
            cargo_type="Паллеты",
            status=BookingStatus.booked,
            pass_token="token",
            pass_pin="330869",
            driver_telegram_id=42,
            driver_chat_id=42,
        )
        with patch("dockbot.bot.mine.get_owned", return_value=trip):
            texts = await self._press("my:pass:1")
        self.assertTrue(any(PASS_EXPIRED in item for item in texts))
        self.assertFalse(self._photos())

        with patch("dockbot.bot.staff.find_pass", side_effect=PassExpired):
            texts = await self._feed_text(
                "330869", StaffFlow.checkpoint, {}, StaffRole.security
            )
        self.assertTrue(any(PASS_EXPIRED in item for item in texts))
        self.assertFalse(self._photos())

    async def test_cancel_with_a_dialog_returns_the_role_keyboard(self) -> None:
        labels = await self._press(
            "bk:abort",
            state=BookFlow.plate,
            data_store={"mode": "create"},
            role=StaffRole.warehouse,
            markup=True,
        )
        self.assertIn("Монитор смены", labels)
        self.assertTrue(any("не сохранена" in item for item in labels if isinstance(item, str)))

    async def _menu(self, role, state=None, as_message: bool = False):
        if as_message:
            await self._feed_message("В меню", role=role, state=state)
        else:
            await self._feed("nav:menu", role=role, state=state)
        return self._keyboard_labels()

    async def _press(self, data, state=None, data_store=None, role=None, markup=False):
        await self._feed(data, role=role, state=state, stored=data_store or {})
        texts = [getattr(call, "text", "") or "" for call in self.session.calls]
        if markup:
            texts.extend(self._keyboard_labels())
        return texts

    async def _alerts(self, data: str) -> list[str]:
        await self._feed(data, stored={})
        return [
            call.text
            for call in self.session.calls
            if getattr(call, "show_alert", False) and getattr(call, "text", None)
        ]

    async def _feed(self, data: str, role=None, state=None, stored=None) -> None:
        self._person = role
        self.session.calls.clear()
        key = self._key()
        await self.dp.storage.set_state(key, state)
        await self.dp.storage.set_data(key, {} if stored is None else stored)
        query = CallbackQuery(
            id=f"cb{self._update_id}",
            from_user=self.user,
            chat_instance="ci",
            data=data,
            message=self.message,
        )
        await self._dispatch(Update(update_id=self._update_id, callback_query=query))

    async def _feed_text(self, text: str, state, stored: dict, role=None) -> list[str]:
        self._person = role
        self.session.calls.clear()
        key = self._key()
        await self.dp.storage.set_state(key, state)
        await self.dp.storage.set_data(key, stored)
        message = self.message.model_copy(update={"text": text})
        await self._dispatch(Update(update_id=self._update_id, message=message))
        return [getattr(call, "text", "") or "" for call in self.session.calls]

    async def _feed_message(self, text: str, role=None, state=None) -> None:
        self._person = role
        self.session.calls.clear()
        key = self._key()
        await self.dp.storage.set_state(key, state)
        await self.dp.storage.set_data(key, {})
        message = self.message.model_copy(update={"text": text})
        await self._dispatch(Update(update_id=self._update_id, message=message))

    async def _dispatch(self, update: Update) -> None:
        from unittest.mock import patch

        def staff(_engine, telegram_id):
            if self._person is None:
                return None
            return StaffMember(
                id=1,
                telegram_id=telegram_id,
                role=self._person,
                display_name="Смена",
            )

        self._update_id += 1
        with (
            patch("dockbot.access.active_staff", staff),
            patch("dockbot.bot.fallback.active_staff", staff),
            patch("dockbot.bot.staff.active_staff", staff),
        ):
            await self.dp.feed_update(self.bot, update)

    def _key(self) -> StorageKey:
        return StorageKey(bot_id=self.bot.id, chat_id=self.chat.id, user_id=self.user.id)

    async def _state(self):
        return await self.dp.storage.get_state(self._key())

    def _photos(self) -> list[object]:
        return [call for call in self.session.calls if getattr(call, "photo", None)]

    def _keyboard_labels(self) -> list[str]:
        labels: list[str] = []
        for call in self.session.calls:
            markup = getattr(call, "reply_markup", None)
            keyboard = getattr(markup, "keyboard", None)
            if keyboard:
                labels.extend(button.text for row in keyboard for button in row)
        return labels


if __name__ == "__main__":
    unittest.main()
