"""Доставка карточки с действующими кнопками при любом формате ответа."""
import asyncio
import logging

from aiogram.types import BufferedInputFile
from sqlalchemy import select
from sqlalchemy.engine import Engine

from dockbot.booking import queue_note
from dockbot.models import SiteSettings
from dockbot.present import card_text
from dockbot.services.cards import booking_png

log = logging.getLogger(__name__)


async def described(engine: Engine, trip, zone, block: str | None) -> str:
    text = card_text(trip, zone, block)
    note = await asyncio.to_thread(queue_note, engine, trip)
    if note:
        return f"{text}\n{note}"
    return text


def _warehouse_address(engine):
    with engine.connect() as conn:
        return conn.scalar(select(SiteSettings.address).where(SiteSettings.id == 1))


async def deliver_card(message, engine, trip, zone, block, markup):
    text = card_text(trip, zone, block)
    try:
        note = await asyncio.to_thread(queue_note, engine, trip)
        if note:
            text += f"\n{note}"
        address = await asyncio.to_thread(_warehouse_address, engine)
        if address:
            text += f"\nАдрес: {address}"
        image = await asyncio.to_thread(booking_png, trip.id, text)
        await message.answer_photo(BufferedInputFile(image, filename=f"booking-{trip.id}.png"),
                                   caption=f"Заявка № {trip.id}", reply_markup=markup)
    except Exception:
        log.warning("Booking image unavailable for %s", trip.id, exc_info=True)
        await message.answer(f"Заявка № {trip.id}\n{text}", reply_markup=markup)
