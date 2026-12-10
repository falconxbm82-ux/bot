"""Отчёт за календарный период в часовом поясе склада."""
import asyncio
import logging
from collections import Counter
from datetime import datetime, time

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from sqlalchemy import Date, cast, func, select

from dockbot.access import active_staff
from dockbot.booking import load_zone
from dockbot.models import Booking, StaffRole
from dockbot.present import STATUS_LABELS
from dockbot.services.charts import PERIODS, Report, bounds, chart_png

router = Router(name="charts")
log = logging.getLogger(__name__)


def periods():
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=label, callback_data=f"chart:{key}") for key, label in PERIODS.items()
    ]])


def load_report(engine, user_id, chat_id, period, *, now=None):
    zone = load_zone(engine)
    first, end = bounds(period, (now or datetime.now(zone)).astimezone(zone).date())
    staff = active_staff(engine, user_id)
    all_bookings = staff is not None and staff.role in (StaffRole.admin, StaffRole.warehouse)
    day = cast(func.timezone(zone.key, Booking.slot_start), Date)
    query = select(day, Booking.status, func.count()).where(
        Booking.slot_start >= datetime.combine(first, time.min, zone),
        Booking.slot_start < datetime.combine(end, time.min, zone),
    )
    if not all_bookings:
        query = query.where(Booking.driver_telegram_id == user_id, Booking.driver_chat_id == chat_id)
    daily, statuses = Counter(), Counter()
    with engine.connect() as conn:
        for local_day, status, count in conn.execute(query.group_by(day, Booking.status)):
            daily[local_day] += count
            statuses[STATUS_LABELS[status]] += count
    return Report(first, end, daily, dict(sorted(statuses.items())), "Все заявки склада" if all_bookings else "Мои заявки")


@router.message(Command("charts"))
@router.message(F.text == "Диаграммы")
async def choose_period(message: Message):
    if message.chat.type != "private":
        await message.answer("Откройте /charts в личном чате с ботом.")
        return
    await message.answer("Разгрузки за текущий период. Выберите период:", reply_markup=periods())


@router.callback_query(F.data.startswith("chart:"))
async def show_report(query: CallbackQuery, engine):
    period = (query.data or "").removeprefix("chart:")
    message = query.message
    if not isinstance(message, Message) or message.chat.type != "private" or period not in PERIODS:
        await query.answer("Период недоступен", show_alert=True)
        return
    await query.answer()
    try:
        report = await asyncio.to_thread(load_report, engine, query.from_user.id, message.chat.id, period)
    except Exception:
        log.exception("Cannot load unloading report")
        await message.answer("Не удалось загрузить данные. Попробуйте ещё раз.", reply_markup=periods())
        return
    try:
        image = await asyncio.to_thread(chart_png, report)
        await message.answer_photo(BufferedInputFile(image, filename="unloading.png"),
                                   caption=f"{report.scope} · {report.title}", reply_markup=periods())
    except Exception:
        log.warning("Cannot send chart image", exc_info=True)
        await message.answer(report.text(), reply_markup=periods())
