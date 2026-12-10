"""Мастер брони и переноса. В базу пишет только подтверждение."""

from __future__ import annotations

import asyncio
import io
import logging
from datetime import date

from aiogram import F, Router
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from sqlalchemy.engine import Engine

from dockbot.booking import (
    DAY_TAKEN,
    HEAVY_CARGOS,
    LIGHT_CARGOS,
    NAME_MISMATCH,
    NOT_LISTED,
    BookingError,
    FieldError,
    SiteNotConfigured,
    SlotTaken,
    available_dates,
    clean_cargo,
    clean_driver_name,
    clean_places,
    clean_make,
    clean_weight_tons,
    booking_profile,
    create_booking,
    roster_problem,
    gates_with_slots,
    window_rules,
    get_owned,
    normalize_plate,
    load_zone,
    offered_cargos,
    pair_booked_on,
    reschedule_booking,
    slots_for_gate,
    window_phrase,
)
from dockbot.documents import DocumentError, discard_document, read_document, save_document
from dockbot.bot.booking_card import deliver_card
from dockbot.bot.driver import BOOK, driver_menu
from dockbot.bot.window import render
from dockbot.bot.ui import (
    CONFIRM,
    DATE_PREFIX,
    MV_OK,
    GATE_PREFIX,
    RESTART,
    SLOT_PREFIX,
    actor_ids,
    BACK,
    CARGO_LABELS,
    CARGO_PREFIX,
    CURRENT_SLOT,
    EDIT,
    back_menu_markup,
    cancel_step_markup,
    cargo_markup,
    dates_markup,
    document_markup,
    weight_markup,
    vehicle_markup,
    gates_markup,
    menu_markup,
    pass_done_markup,
    slots_markup,
    summary_markup,
)
from dockbot.passes import qr_png
from dockbot.present import pass_caption, summary_text

log = logging.getLogger(__name__)
router = Router(name="wizard")
_busy: set[tuple[int, int]] = set()
WIZARD_DAYS = 7


class BookFlow(StatesGroup):
    vehicle = State()
    cargo_pick = State()
    weight = State()
    weight_note = State()
    places = State()
    date = State()
    gate = State()
    slot = State()
    plate = State()
    make = State()
    driver_name = State()
    document = State()
    document_check = State()
    cargo = State()
    cargo_note = State()
    summary = State()


class MoveFlow(StatesGroup):
    date = State()
    gate = State()
    slot = State()
    summary = State()


@router.callback_query(F.data == BOOK)
async def begin_booking(query: CallbackQuery, state: FSMContext, engine: Engine) -> None:
    await state.set_data({"mode": "create"})
    await show_vehicle(query, state, engine)


@router.callback_query(BookFlow.vehicle, F.data.startswith("bk:veh:"))
async def pick_vehicle(query: CallbackQuery, state: FSMContext, engine: Engine) -> None:
    kind = (query.data or "").removeprefix("bk:veh:")
    if kind not in {"light", "heavy"}:
        await query.answer("Кнопка устарела", show_alert=True)
        return
    await state.update_data(vehicle=kind)
    await show_cargo_pick(query, state, engine)


@router.callback_query(BookFlow.cargo_pick, F.data.startswith(CARGO_PREFIX))
async def pick_cargo_first(query: CallbackQuery, state: FSMContext) -> None:
    code = (query.data or "").removeprefix(CARGO_PREFIX)
    data = await state.get_data()
    if code == "other" and data.get("vehicle") != "light":
        await state.set_state(BookFlow.cargo_note)
        await render(query, state, "Напишите тип груза.", cancel_step_markup())
        return
    label = _cargo_label(data, code)
    if label is None:
        await query.answer("Кнопка устарела", show_alert=True)
        return
    await state.update_data(cargo=label)
    await show_weight(query, state)


@router.callback_query(BookFlow.weight, F.data.startswith("bk:weight:"))
async def pick_weight(query: CallbackQuery, state: FSMContext, engine: Engine) -> None:
    raw = (query.data or "").removeprefix("bk:weight:")
    data = await state.get_data()
    vehicle = data.get("vehicle") or "heavy"
    if raw == "other":
        await state.set_state(BookFlow.weight_note)
        await render(query, state, _weight_hint(vehicle), cancel_step_markup())
        return
    if not raw.isdigit() or not _weight_allowed(int(raw), vehicle):
        await query.answer("Кнопка устарела", show_alert=True)
        return
    await state.update_data(weight_kg=int(raw))
    await _after_weight(query, state, engine)


@router.message(BookFlow.weight_note, F.text)
async def weight_text(message: Message, state: FSMContext, engine: Engine) -> None:
    if await _aborted_text(message, state):
        return
    try:
        data = await state.get_data()
        weight_kg = clean_weight_tons(message.text or "", data.get("vehicle") or "heavy")
    except FieldError as exc:
        await render(message, state, str(exc))
        return
    await state.update_data(weight_kg=weight_kg)
    await _after_weight(message, state, engine)


@router.message(BookFlow.document, F.photo)
async def document_photo(message: Message, state: FSMContext, engine: Engine) -> None:
    user = message.from_user
    if user is None or not message.photo:
        return
    image = await _photo_bytes(message)
    data = await state.get_data()
    plate = data.get("plate") or ""
    name = data.get("driver_name") or ""
    if not plate or not name:
        await render(message, state, "Сначала укажите госномер и ФИО.")
        return
    try:
        reading = await asyncio.to_thread(read_document, image or b"", plate, name)
        stored = await asyncio.to_thread(save_document, image or b"")
    except DocumentError as exc:
        await render(message, state, str(exc))
        return
    file_id = message.photo[-1].file_id
    if not file_id or not file_id.strip():
        discard_document(stored)
        await render(message, state, "Фото пустое. Пришлите снимок документа.")
        return
    previous = data.get("doc_name")
    if previous and previous != stored:
        discard_document(previous)
    await state.update_data(doc_file_id=file_id.strip(), doc_name=stored)
    if reading.confident and reading.verdict == "match":
        await state.update_data(doc_result=reading.verdict)
        await show_summary(message, state, engine)
        return
    if reading.confident and reading.verdict == "mismatch":
        await _reject_document(message, state, stored)
        return
    await state.update_data(doc_result=None)
    await state.set_state(BookFlow.document_check)
    if reading.gap:
        prompt = "Авточтение недоступно. Сверьте госномер и ФИО с записью."
    else:
        prompt = "Текст на фото разобран не до конца. Сверьте госномер и ФИО с записью."
    await render(message, state, prompt, reply_markup=document_markup())


@router.message(BookFlow.document)
async def document_missing(message: Message, state: FSMContext) -> None:
    if await _aborted_text(message, state):
        return
    await render(message, state,
        "Нужно фото документа: путевой лист или водительское удостоверение. Пустой кадр не подойдёт.",
        reply_markup=cancel_step_markup(),
    )


@router.callback_query(BookFlow.document_check, F.data.startswith("bk:doc:"))
async def document_choice(query: CallbackQuery, state: FSMContext, engine: Engine) -> None:
    verdict = (query.data or "").removeprefix("bk:doc:")
    if verdict not in {"match", "mismatch"}:
        await query.answer("Кнопка устарела", show_alert=True)
        return
    data = await state.get_data()
    if not data.get("doc_name") or not data.get("doc_file_id"):
        await render(query, state, "Фото пустое. Пришлите снимок документа.", cancel_step_markup())
        await state.set_state(BookFlow.document)
        return
    if verdict == "mismatch":
        await _reject_document(query, state, data.get("doc_name"))
        return
    await state.update_data(doc_result=verdict)
    await show_summary(query, state, engine)


async def show_vehicle(
    event: Message | CallbackQuery, state: FSMContext, engine: Engine
) -> None:
    del engine
    await state.set_state(BookFlow.vehicle)
    await render(event, state, "Вид транспорта.", vehicle_markup())


async def show_cargo_pick(
    event: Message | CallbackQuery, state: FSMContext, engine: Engine
) -> None:
    data = await state.get_data()
    vehicle = data.get("vehicle") or "heavy"
    rows = await asyncio.to_thread(offered_cargos, engine, vehicle)
    minutes = {code: shown for code, _label, shown in rows}
    await state.set_state(BookFlow.cargo_pick)
    text = "Тип груза. Минуты разгрузки указаны на кнопке."
    if vehicle == "light":
        text = "Тип груза для малотоннажного. Минуты разгрузки указаны на кнопке."
    await render(event, state, text, cargo_markup(minutes, vehicle))


async def show_weight(event: Message | CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    vehicle = data.get("vehicle") or "heavy"
    await state.set_state(BookFlow.weight)
    text = "Вес груза в тоннах."
    if vehicle == "light":
        text = "Вес груза в тоннах. Для малотоннажного не больше 5."
    await render(event, state, text, weight_markup(vehicle))


async def show_document(
    event: Message | CallbackQuery, state: FSMContext, preface: str | None = None
) -> None:
    await state.set_state(BookFlow.document)
    text = (
        "Фото документа: путевой лист или водительское удостоверение. "
        "На снимке должны быть госномер и ФИО."
    )
    if preface:
        text = f"{preface}\n{text}"
    await render(event, state, text, cancel_step_markup())


async def show_places(event: Message | CallbackQuery, state: FSMContext) -> None:
    await state.set_state(BookFlow.places)
    await render(event, state, "Число мест.", cancel_step_markup())


@router.message(BookFlow.places, F.text)
async def places_step(message: Message, state: FSMContext, engine: Engine) -> None:
    if await _aborted_text(message, state):
        return
    try:
        count = clean_places(message.text or "")
    except FieldError as exc:
        await render(message, state, str(exc))
        return
    await state.update_data(places=count)
    await _after_places(message, state, engine)


async def _after_weight(
    event: Message | CallbackQuery, state: FSMContext, engine: Engine
) -> None:
    data = await state.get_data()
    if not data.get("places"):
        await show_places(event, state)
        return
    await _after_places(event, state, engine)


async def _after_places(
    event: Message | CallbackQuery, state: FSMContext, engine: Engine
) -> None:
    data = await state.get_data()
    phrase = await _phrase(engine, data)
    if data.get("driver_name"):
        await show_document(event, state, phrase or None)
        return
    await show_dates(event, state, engine)


async def begin_move(
    query: CallbackQuery, state: FSMContext, engine: Engine, booking_id: int
) -> None:
    await state.set_data({"mode": "move", "booking_id": booking_id})
    await show_dates(query, state, engine)


@router.callback_query(
    StateFilter(BookFlow.date, MoveFlow.date), F.data.startswith(DATE_PREFIX)
)
async def pick_date(query: CallbackQuery, state: FSMContext, engine: Engine) -> None:
    try:
        day = date.fromisoformat(query.data.removeprefix(DATE_PREFIX))
    except ValueError:
        await query.answer()
        return
    await state.update_data(date=day.isoformat(), gate_id=None, gate_label=None, clock_label=None, slot_ts=None)
    await show_gates(query, state, engine)


@router.callback_query(
    StateFilter(BookFlow.gate, MoveFlow.gate), F.data.startswith(GATE_PREFIX)
)
async def pick_gate(query: CallbackQuery, state: FSMContext, engine: Engine) -> None:
    raw = query.data.removeprefix(GATE_PREFIX)
    if not raw.isdigit():
        await query.answer()
        return
    await state.update_data(gate_id=int(raw), gate_label=None, clock_label=None, slot_ts=None)
    await show_slots(query, state, engine)


@router.callback_query(
    StateFilter(BookFlow.slot, MoveFlow.slot), F.data.startswith(SLOT_PREFIX)
)
async def pick_slot(query: CallbackQuery, state: FSMContext, engine: Engine) -> None:
    raw = query.data.removeprefix(SLOT_PREFIX)
    if not raw.isdigit():
        await query.answer()
        return
    await state.update_data(slot_ts=int(raw))
    data = await state.get_data()
    selected = await _slot_from_state(engine, data)
    if selected is None:
        await show_slots(query, state, engine, preface="Это окно больше недоступно.")
        return
    zone = await asyncio.to_thread(load_zone, engine)
    await state.update_data(gate_label=selected.gate_code, clock_label=f"{selected.start.astimezone(zone):%H:%M}–{selected.end.astimezone(zone):%H:%M}")
    if data.get("mode") == "move":
        await show_summary(query, state, engine)
        return
    if all(data.get(key) for key in ("plate", "make", "driver_name", "cargo")):
        if not data.get("places"):
            await show_places(query, state)
            return
        if data.get("doc_result") != "match":
            await show_document(query, state)
            return
        await show_summary(query, state, engine)
        return
    await state.set_state(BookFlow.plate)
    await render(
        query, state,
        "Госномер, например А123ВС178.",
        cancel_step_markup(),
    )


@router.message(BookFlow.plate, F.text)
async def plate_step(message: Message, state: FSMContext) -> None:
    if await _aborted_text(message, state):
        return
    await _accept_field(
        message,
        state,
        _plate_field,
        "plate",
        BookFlow.make,
        "Марка машины.",
    )


@router.message(BookFlow.make, F.text)
async def make_step(message: Message, state: FSMContext) -> None:
    if await _aborted_text(message, state):
        return
    await _accept_field(
        message, state, clean_make, "make", BookFlow.driver_name, "ФИО водителя."
    )


@router.message(BookFlow.driver_name, F.text)
async def name_step(message: Message, state: FSMContext, engine: Engine) -> None:
    if await _aborted_text(message, state):
        return
    try:
        field = clean_driver_name(message.text or "")
    except FieldError as exc:
        await render(message, state, str(exc))
        return
    data = await state.get_data()
    plate = data.get("plate") or ""
    if not await _party_allowed(message, state, engine, plate, field.value, data):
        return
    await state.update_data(driver_name=field.value)
    data = await state.get_data()
    if data.get("cargo") and data.get("weight_kg"):
        if not data.get("places"):
            await show_places(message, state)
            return
        await show_document(message, state)
        return
    if data.get("cargo"):
        await show_weight(message, state)
        return
    vehicle = data.get("vehicle") or "heavy"
    await state.set_state(BookFlow.cargo)
    await render(message, state, "Тип груза.", reply_markup=cargo_markup(vehicle=vehicle))


@router.callback_query(BookFlow.cargo, F.data.startswith(CARGO_PREFIX))
async def cargo_button(query: CallbackQuery, state: FSMContext, engine: Engine) -> None:
    code = (query.data or "").removeprefix(CARGO_PREFIX)
    data = await state.get_data()
    if code == "other" and data.get("vehicle") != "light":
        await state.set_state(BookFlow.cargo_note)
        await render(query, state, "Напишите тип груза.", cancel_step_markup())
        return
    label = _cargo_label(data, code)
    if label is None:
        await query.answer("Кнопка устарела", show_alert=True)
        return
    await state.update_data(cargo=label)
    data = await state.get_data()
    if data.get("weight_kg") and data.get("driver_name"):
        if not data.get("places"):
            await show_places(query, state)
            return
        await show_document(query, state)
        return
    if data.get("weight_kg"):
        if not data.get("places"):
            await show_places(query, state)
            return
        await show_dates(query, state, engine)
        return
    await show_weight(query, state)


@router.message(BookFlow.cargo, F.text)
async def cargo_step(message: Message, state: FSMContext) -> None:
    if await _aborted_text(message, state):
        return
    data = await state.get_data()
    vehicle = data.get("vehicle") or "heavy"
    hint = "Выберите тип груза кнопкой."
    if vehicle != "light":
        hint = "Выберите тип груза кнопкой. Другое, если своего варианта нет."
    await render(message, state, hint, reply_markup=cargo_markup(vehicle=vehicle))


@router.message(BookFlow.cargo_note, F.text)
async def cargo_note(message: Message, state: FSMContext, engine: Engine) -> None:
    if await _aborted_text(message, state):
        return
    try:
        field = clean_cargo(message.text or "")
    except FieldError as exc:
        await render(message, state, str(exc))
        return
    await state.update_data(cargo=field.value)
    data = await state.get_data()
    if not data.get("weight_kg"):
        await show_weight(message, state)
        return
    if not data.get("places"):
        await show_places(message, state)
        return
    if data.get("driver_name"):
        await show_document(message, state)
        return
    await show_dates(message, state, engine)


@router.callback_query(F.data == CURRENT_SLOT)
async def current_slot(query: CallbackQuery) -> None:
    await query.answer("Это текущее окно. Выберите другое.", show_alert=True)


@router.callback_query(StateFilter(BookFlow.gate, MoveFlow.gate), F.data == BACK)
async def back_to_dates(query: CallbackQuery, state: FSMContext, engine: Engine) -> None:
    await show_dates(query, state, engine)


@router.callback_query(StateFilter(BookFlow.slot, MoveFlow.slot), F.data == BACK)
async def back_to_gates(query: CallbackQuery, state: FSMContext, engine: Engine) -> None:
    await show_gates(query, state, engine)


@router.callback_query(F.data == EDIT)
async def edit_details(query: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    if data.get("mode") == "move" or not data.get("slot_ts"):
        raise SkipHandler()
    discard_document(data.get("doc_name"))
    kept = {
        "mode": "create",
        "date": data.get("date"),
        "gate_id": data.get("gate_id"),
        "slot_ts": data.get("slot_ts"),
        "vehicle": data.get("vehicle"),
        "cargo": data.get("cargo"),
        "weight_kg": data.get("weight_kg"),
        "places": data.get("places"),
        "window_id": data.get("window_id"),
        "clock_label": data.get("clock_label"),
        "gate_label": data.get("gate_label"),
    }
    await state.set_data(kept)
    await state.set_state(BookFlow.plate)
    await render(
        query, state,
        "Госномер, например А123ВС178. Дата и слот сохранены.",
        cancel_step_markup(),
    )


@router.callback_query(StateFilter(BookFlow.summary, MoveFlow.summary), F.data == RESTART)
async def restart(query: CallbackQuery, state: FSMContext, engine: Engine) -> None:
    data = await state.get_data()
    discard_document(data.get("doc_name"))
    kept = {"mode": data.get("mode", "create"), "window_id": data.get("window_id")}
    if kept["mode"] == "move":
        kept["booking_id"] = data.get("booking_id")
    await state.set_data(kept)
    if kept["mode"] == "move":
        await show_dates(query, state, engine)
    else:
        await show_vehicle(query, state, engine)


@router.callback_query(
    StateFilter(BookFlow.summary, MoveFlow.summary), F.data.in_({CONFIRM, MV_OK})
)
async def confirm(query: CallbackQuery, state: FSMContext, engine: Engine) -> None:
    ids = actor_ids(query)
    if ids is None or ids in _busy:
        await query.answer()
        return
    _busy.add(ids)
    try:
        data = await state.get_data()
        telegram_id, chat_id = ids
        moving = data.get("mode") == "move"
        slot = await _slot_from_state(engine, data)
        if slot is None:
            await show_slots(
                query, state, engine, preface="Это окно больше недоступно."
            )
            return
        if moving and not data.get("booking_id"):
            await state.clear()
            await render(query, state, "Сводка устарела. Начните заново.", driver_menu())
            return
        if not moving and not all(
            data.get(key)
            for key in ("plate", "make", "driver_name", "cargo", "weight_kg", "places")
        ):
            await state.clear()
            await render(query, state, "Сводка устарела. Начните заново.", driver_menu())
            return
        if not moving and data.get("doc_result") != "match":
            if data.get("doc_result") == "mismatch":
                await render(query, state, _MISMATCH_TEXT)
                return
            await show_document(query, state)
            return
        try:
            if moving:
                trip = await asyncio.to_thread(
                    reschedule_booking,
                    engine,
                    telegram_id=telegram_id,
                    chat_id=chat_id,
                    booking_id=int(data["booking_id"]),
                    gate_id=slot.gate_id,
                    slot_start=slot.start,
                )
            else:
                trip = await asyncio.to_thread(
                    create_booking,
                    engine,
                    gate_id=slot.gate_id,
                    slot_start=slot.start,
                    plate=data["plate"],
                    make=data["make"],
                    driver_name=data["driver_name"],
                    cargo_type=data["cargo"],
                    telegram_id=telegram_id,
                    chat_id=chat_id,
                    vehicle=data.get("vehicle") or "heavy",
                    weight_kg=int(data["weight_kg"]),
                    doc_file_id=data.get("doc_file_id"),
                    doc_name=data.get("doc_name"),
                    doc_result=data.get("doc_result"),
                    place_count=int(data["places"]),
                )
        except SlotTaken as exc:
            await show_slots(query, state, engine, preface=str(exc))
            return
        except BookingError as exc:
            if str(exc) == DAY_TAKEN:
                await state.set_state(BookFlow.plate)
                await render(
                    query, state,
                    f"{exc}\nГосномер, например А123ВС178. Дата и слот сохранены.",
                    cancel_step_markup(),
                )
                return
            await render(query, state, str(exc))
            return
        await state.clear()
        zone = await asyncio.to_thread(load_zone, engine)
        # Состояние уже очищено: повторное нажатие не создаст вторую заявку.
        if isinstance(query.message, Message):
            try:
                await query.message.edit_text(f"Заявка № {trip.id} сохранена.")
            except TelegramBadRequest:
                log.info("Confirmation window unavailable for booking %s", trip.id)
        await _send_pass(
            query,
            trip.pass_token,
            pass_caption(trip, zone),
            trip.id,
            preface="Бронь перенесена." if moving else None,
        )
        if isinstance(query.message, Message):
            await deliver_card(query.message, engine, trip, zone, None, pass_done_markup(trip.id))
    finally:
        _busy.discard(ids)


async def show_dates(
    event: Message | CallbackQuery,
    state: FSMContext,
    engine: Engine,
    preface: str | None = None,
) -> None:
    data = await state.get_data()
    moving = data.get("mode") == "move"
    ignore = int(data["booking_id"]) if moving and data.get("booking_id") else None
    try:
        cargo, vehicle, weight = await _party(engine, data)
        dates = await asyncio.to_thread(
            available_dates,
            engine,
            ignore_booking_id=ignore,
            cargo=cargo,
            vehicle=vehicle,
            weight_kg=weight,
        )
    except SiteNotConfigured as exc:
        await state.clear()
        await render(event, state, str(exc), driver_menu())
        return
    dates = dates[:WIZARD_DAYS]
    await state.set_state(MoveFlow.date if moving else BookFlow.date)
    if not dates:
        text = prompt_with_phrase(
            "Нет свободных окон. Нажмите «В меню» или попробуйте позже.",
            await _phrase(engine, data),
            preface,
        )
        await render(event, state, text, menu_markup())
        return
    text = prompt_with_phrase("Выберите дату.", await _phrase(engine, data), preface)
    await render(event, state, text, dates_markup(dates))


async def show_gates(
    event: Message | CallbackQuery,
    state: FSMContext,
    engine: Engine,
    preface: str | None = None,
) -> None:
    data = await state.get_data()
    moving = data.get("mode") == "move"
    ignore = int(data["booking_id"]) if moving and data.get("booking_id") else None
    day = date.fromisoformat(data["date"])
    try:
        cargo, vehicle, weight = await _party(engine, data)
        gates = await asyncio.to_thread(
            gates_with_slots,
            engine,
            day,
            ignore_booking_id=ignore,
            cargo=cargo,
            vehicle=vehicle,
            weight_kg=weight,
        )
    except SiteNotConfigured as exc:
        await state.clear()
        await render(event, state, str(exc), driver_menu())
        return
    await state.set_state(MoveFlow.gate if moving else BookFlow.gate)
    if not gates:
        await state.set_state(MoveFlow.gate if moving else BookFlow.gate)
        await render(
            event, state,
            "Свободных ворот нет. Вернитесь к дате или откройте меню.",
            back_menu_markup(),
        )
        return
    text = "Выберите ворота."
    if preface:
        text = f"{preface}\n{text}"
    await render(event, state, text, gates_markup(gates))


async def show_slots(
    event: Message | CallbackQuery,
    state: FSMContext,
    engine: Engine,
    preface: str | None = None,
) -> None:
    data = await state.get_data()
    slot = await _slot_choices(engine, data)
    if slot is None:
        await show_gates(event, state, engine, preface=preface)
        return
    choices, zone = slot
    moving = data.get("mode") == "move"
    if not choices:
        await state.set_state(MoveFlow.slot if moving else BookFlow.slot)
        await render(
            event, state,
            "Свободных слотов нет. Вернитесь к воротам или откройте меню.",
            back_menu_markup(),
        )
        return
    current = None
    if moving and data.get("booking_id"):
        ids = actor_ids(event)
        if ids is not None:
            try:
                trip = await asyncio.to_thread(
                    get_owned, engine, ids[0], ids[1], int(data["booking_id"])
                )
                current = trip.slot_start
            except BookingError:
                current = None
    await state.set_state(MoveFlow.slot if moving else BookFlow.slot)
    text = prompt_with_phrase("Выберите время.", await _phrase(engine, data), preface)
    await render(event, state, text, slots_markup(choices, zone, current))


async def show_summary(
    event: Message | CallbackQuery, state: FSMContext, engine: Engine
) -> None:
    data = await state.get_data()
    found = await _slot_choices(engine, data)
    if found is None:
        await show_dates(event, state, engine)
        return
    choices, zone = found
    slot_ts = data.get("slot_ts")
    selected = next(
        (slot for slot in choices if int(slot.start.timestamp()) == slot_ts),
        None,
    )
    if selected is None:
        await show_slots(event, state, engine, preface="Это окно больше недоступно.")
        return
    moving = data.get("mode") == "move"
    if moving:
        ids = actor_ids(event)
        if ids is None:
            await render(event, state, "Бронь не найдена.")
            return
        try:
            trip = await asyncio.to_thread(
                get_owned, engine, ids[0], ids[1], int(data["booking_id"])
            )
        except BookingError as exc:
            await state.clear()
            await render(event, state, str(exc), driver_menu())
            return
        plate, make, driver_name, cargo = (
            trip.plate,
            trip.make,
            trip.driver_name,
            trip.cargo_type,
        )
        weight_kg = trip.weight_kg
        document = None
        places = trip.place_count
        await state.set_state(MoveFlow.summary)
    else:
        plate = data.get("plate", "")
        make = data.get("make", "")
        driver_name = data.get("driver_name", "")
        cargo = data.get("cargo", "")
        weight_kg = data.get("weight_kg")
        document = _doc_label(data.get("doc_result"))
        places = data.get("places")
        await state.set_state(BookFlow.summary)
    formula = await _phrase(engine, data)
    await render(
        event, state,
        summary_text(
            start=selected.start,
            end=selected.end,
            gate_code=selected.gate_code,
            plate=plate,
            make=make,
            driver_name=driver_name,
            cargo_type=cargo,
            zone=zone,
            moving=moving,
            rules=await asyncio.to_thread(window_rules, engine),
            vehicle=None if moving else data.get("vehicle"),
            weight_kg=weight_kg,
            document=document,
            formula=formula or None,
            places=places,
        ),
        summary_markup(moving),
    )


async def _party(
    engine: Engine, data: dict
) -> tuple[str | None, str | None, int | None]:
    if data.get("mode") == "move" and data.get("booking_id"):
        profile = await asyncio.to_thread(
            booking_profile, engine, int(data["booking_id"])
        )
        if profile is not None:
            return profile
    weight = data.get("weight_kg")
    return data.get("cargo"), data.get("vehicle"), None if weight is None else int(weight)


def prompt_with_phrase(body: str, phrase: str, preface: str | None) -> str:
    """Формула окна один раз. Чужое вступление остаётся над ней."""
    lines: list[str] = []
    if preface and preface != phrase:
        lines.append(preface)
    if phrase:
        lines.append(phrase)
    lines.append(body)
    return "\n".join(lines)


async def _phrase(engine: Engine, data: dict) -> str:
    cargo, vehicle, weight = await _party(engine, data)
    if not cargo or weight is None:
        return ""
    return await asyncio.to_thread(
        window_phrase, engine, cargo, int(weight), vehicle or "heavy"
    )


def _cargo_label(data: dict, code: str) -> str | None:
    vehicle = data.get("vehicle") or "heavy"
    allowed = LIGHT_CARGOS if vehicle == "light" else HEAVY_CARGOS
    if code not in {item[0] for item in allowed}:
        return None
    return CARGO_LABELS.get(code)


def _weight_allowed(kg: int, vehicle: str) -> bool:
    limit = 5000 if vehicle == "light" else 40000
    return 1000 <= kg <= limit and kg % 1000 == 0


def _weight_hint(vehicle: str) -> str:
    limit = 5 if vehicle == "light" else 40
    return f"Вес в тоннах, целое число от 1 до {limit}."


async def _party_allowed(
    message: Message,
    state: FSMContext,
    engine: Engine,
    plate: str,
    name: str,
    data: dict,
) -> bool:
    try:
        problem = await asyncio.to_thread(roster_problem, engine, plate, name)
    except FieldError as exc:
        await render(message, state, str(exc))
        return False
    if problem == NAME_MISMATCH:
        await render(message, state, NAME_MISMATCH)
        return False
    if problem:
        await state.set_state(BookFlow.plate)
        await render(message, state,
            f"{NOT_LISTED}\nГосномер, например А123ВС178.",
            reply_markup=cancel_step_markup(),
        )
        return False
    if data.get("date"):
        day = date.fromisoformat(data["date"])
        taken = await asyncio.to_thread(pair_booked_on, engine, day, plate, name)
        if taken:
            await state.set_state(BookFlow.plate)
            await render(message, state,
                f"{DAY_TAKEN}\nГосномер, например А123ВС178. Дата и слот сохранены.",
                reply_markup=cancel_step_markup(),
            )
            return False
    return True


async def _slot_from_state(engine: Engine, data: dict):
    found = await _slot_choices(engine, data)
    if found is None:
        return None
    choices, _zone = found
    slot_ts = data.get("slot_ts")
    return next(
        (slot for slot in choices if int(slot.start.timestamp()) == slot_ts),
        None,
    )


async def _slot_choices(engine: Engine, data: dict):
    if not data.get("date") or data.get("gate_id") is None:
        return None
    moving = data.get("mode") == "move"
    ignore = int(data["booking_id"]) if moving and data.get("booking_id") else None
    day = date.fromisoformat(data["date"])
    try:
        cargo, vehicle, weight = await _party(engine, data)
        choices = await asyncio.to_thread(
            slots_for_gate,
            engine,
            day,
            int(data["gate_id"]),
            ignore_booking_id=ignore,
            cargo=cargo,
            vehicle=vehicle,
            weight_kg=weight,
        )
        zone = await asyncio.to_thread(load_zone, engine)
    except SiteNotConfigured:
        return None
    return choices, zone


async def _accept_field(message, state, cleaner, key, nxt, question: str) -> None:
    try:
        field = cleaner(message.text or "")
    except FieldError as exc:
        await render(message, state, str(exc))
        return
    if field.notice:
        question = f"{field.notice}: {field.value}\n{question}"
    await state.update_data(**{key: field.value})
    await state.set_state(nxt)
    await render(message, state, question, reply_markup=cancel_step_markup())


def _plate_field(raw: str):
    from dockbot.booking import FieldValue

    return FieldValue(normalize_plate(raw), None)


async def _aborted_text(message: Message, state: FSMContext) -> bool:
    if (message.text or "").strip().casefold() != "отмена":
        return False
    data = await state.get_data()
    await state.clear()
    discard_document(data.get("doc_name"))
    if data.get("mode") == "move":
        text = "Диалог сброшен. Бронь не изменена."
    else:
        text = "Диалог сброшен. Запись не сохранена."
    await render(message, state, text, reply_markup=driver_menu())
    return True


_MISMATCH_TEXT = (
    "Документ: расхождение. Данные не сходятся. "
    "ФИО на фото не совпадает с анкетой. Запись не завершена."
)


async def _reject_document(event: Message | CallbackQuery, state: FSMContext, name: str | None) -> None:
    discard_document(name)
    await state.update_data(doc_file_id=None, doc_name=None, doc_result=None)
    await state.set_state(BookFlow.document)
    await render(event, state, _MISMATCH_TEXT, cancel_step_markup())


def _doc_label(result: str | None) -> str | None:
    if result == "match":
        return "Документ: сходится"
    if result == "mismatch":
        return "Документ: расхождение"
    return None


async def _photo_bytes(message: Message) -> bytes | None:
    if not message.photo:
        return None
    buffer = io.BytesIO()
    try:
        await message.bot.download(message.photo[-1], destination=buffer)
    except Exception:
        return None
    return buffer.getvalue()


async def _send_pass(
    query: CallbackQuery,
    token: str,
    caption: str,
    booking_id: int,
    preface: str | None,
) -> None:
    from aiogram.types import BufferedInputFile

    await query.answer()
    message = query.message
    if message is None or not hasattr(message, "answer_photo"):
        return
    try:
        if preface:
            await message.answer(preface)
        await message.answer_photo(
            BufferedInputFile(qr_png(token), filename="pass.png"),
            caption=caption,
        )
        await message.answer(
            "Пропуск выше. PIN указан в подписи к фото.",
            reply_markup=pass_done_markup(booking_id),
        )
        await message.answer("Меню водителя.", reply_markup=driver_menu())
    except Exception:
        log.warning("pass image was not delivered for booking %s", booking_id)
        await message.answer(
            "Запись сохранена. Откройте «Мои брони» и нажмите «Показать пропуск»."
        )
