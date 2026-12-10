"""Один редактируемый экран для черновика бронирования."""
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, Message, ReplyKeyboardMarkup

from .ui import cancel_step_markup


def overview(data):
    fields = []
    for key, label in (("cargo", "Груз"), ("weight_kg", "Масса, кг"), ("places", "Мест"),
                       ("date", "Дата"), ("gate_label", "Ворота"), ("clock_label", "Время"),
                       ("plate", "Госномер"), ("make", "Марка"), ("driver_name", "ФИО")):
        if data.get(key):
            fields.append(f"{label}: {data[key]}")
    return "\n".join(fields)


async def render(event, state, text, reply_markup=None):
    callback = isinstance(event, CallbackQuery)
    message = event.message if callback else event
    if callback:
        await event.answer()
    if not isinstance(message, Message):
        return
    data = await state.get_data()
    if isinstance(reply_markup, ReplyKeyboardMarkup):
        await message.answer(text, reply_markup=reply_markup)
        return
    current = await state.get_state()
    if not (current or "").endswith(":summary"):
        summary = overview(data)
        if summary:
            text = f"{summary}\n\n{text}"
    markup = reply_markup or cancel_step_markup()
    anchor = data.get("window_id")
    if anchor:
        try:
            await message.bot.edit_message_text(chat_id=message.chat.id, message_id=anchor,
                                                text=text, reply_markup=markup)
            return
        except TelegramBadRequest as exc:
            detail = str(exc).lower()
            if "message is not modified" in detail:
                return
            # При удалении окна отправляем новое и запоминаем его идентификатор.
            if "message to edit not found" not in detail and "can't be edited" not in detail:
                raise
    sent = await message.answer(text, reply_markup=markup)
    await state.update_data(window_id=sent.message_id)


async def current_window(handler, event, data):
    """Старые кнопки мастера не должны изменять новый черновик."""
    action = event.data or ""
    if action.startswith(("bk:", "mv:ok")) or action == "nav:back":
        state = data.get("state")
        stored = await state.get_data() if state else {}
        anchor = stored.get("window_id")
        if anchor and action != "bk:book" and getattr(event.message, "message_id", None) != anchor:
            await event.answer("Откройте текущее окно записи.", show_alert=True)
            return
    return await handler(event, data)
