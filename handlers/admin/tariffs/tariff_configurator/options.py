import re

from datetime import datetime

from aiogram import F
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from database.models import Tariff
from filters.admin import IsAdminFilter
from handlers.menu_dialog import menu_response, remember_menu

from ...panel.headers import menu_text, quote
from .. import router
from .common import (
    TariffConfigState,
    build_cancel_config_kb,
    build_config_menu_kb,
    build_config_summary_text,
)


@router.callback_query(F.data.startswith("cfg_edit_devices|"), TariffConfigState.choosing_section, IsAdminFilter())
async def ask_devices_config(callback: CallbackQuery, state: FSMContext):
    tariff_id = int(callback.data.split("|")[1])
    await state.set_state(TariffConfigState.entering_devices)
    await state.update_data(tariff_id=tariff_id)

    text = menu_text(
        "Варианты устройств",
        "Пришлите список через пробел или запятую.",
        quote("Например: <code>1 3 5</code>"),
        quote(
            "<code>0</code> в списке — вариант «безлимит».",
            "Один только <code>0</code> — выбор устройств отключён, остаётся базовый лимит тарифа.",
        ),
    )
    await callback.message.edit_text(text=text, reply_markup=build_cancel_config_kb(tariff_id))
    await remember_menu(callback.message, state)


@router.message(TariffConfigState.entering_devices, IsAdminFilter())
async def save_devices_config(message: Message, state: FSMContext, session: AsyncSession):
    respond = await menu_response(message, state)
    data = await state.get_data()
    tariff_id = data["tariff_id"]
    raw_text = (message.text or "").strip()

    result = await session.execute(select(Tariff).where(Tariff.id == tariff_id))
    tariff = result.scalar_one_or_none()
    if not tariff:
        await respond(menu_text("Конфигуратор", "❌ Тариф не найден."))
        await state.clear()
        return

    if raw_text == "0":
        tariff.device_options = None
    else:
        try:
            parts = [p for p in re.split(r"[,\s]+", raw_text) if p.strip()]
            if not parts:
                raise ValueError
            values: list[int] = []
            for part in parts:
                v = int(part)
                if v < 0:
                    raise ValueError
                values.append(v)
            values = sorted(set(values))
            tariff.device_options = values
        except Exception:
            await respond(
                menu_text(
                    "Некорректные значения",
                    "Нужны числа 0 и больше через пробел или запятую.",
                    quote("Например: <code>1 3 5</code>"),
                ),
                reply_markup=build_cancel_config_kb(tariff_id),
            )
            return

    tariff.updated_at = datetime.utcnow()

    await state.set_state(TariffConfigState.choosing_section)

    text = build_config_summary_text(tariff)
    await respond(text=text, reply_markup=build_config_menu_kb(tariff_id))


@router.callback_query(F.data.startswith("cfg_edit_traffic|"), TariffConfigState.choosing_section, IsAdminFilter())
async def ask_traffic_config(callback: CallbackQuery, state: FSMContext):
    tariff_id = int(callback.data.split("|")[1])
    await state.set_state(TariffConfigState.entering_traffic)
    await state.update_data(tariff_id=tariff_id)

    text = menu_text(
        "Трафик при покупке и продлении",
        "Пришлите список ГБ через пробел или запятую.",
        quote("Например: <code>100 200 500</code>"),
        quote(
            "<code>0</code> в списке — вариант «безлимит».",
            "Один только <code>0</code> — выбор трафика отключён, остаётся базовый лимит тарифа.",
        ),
    )
    await callback.message.edit_text(text=text, reply_markup=build_cancel_config_kb(tariff_id))
    await remember_menu(callback.message, state)


@router.callback_query(F.data.startswith("cfg_edit_packs|"), TariffConfigState.choosing_section, IsAdminFilter())
async def ask_traffic_packs(callback: CallbackQuery, state: FSMContext):
    """Запрашивает объёмы пакетов для докупки."""
    tariff_id = int(callback.data.split("|")[1])
    await state.set_state(TariffConfigState.entering_traffic_packs)
    await state.update_data(tariff_id=tariff_id)
    await callback.message.edit_text(
        menu_text(
            "Пакеты трафика для докупки",
            "Введите объёмы в ГБ через запятую или пробел. Каждый пакет прибавляется к текущему лимиту.",
            quote(
                "Например, <code>100 200 300</code> даст выбор +100, +200 или +300 ГБ.",
                "Отправьте <code>авто</code>, чтобы вернуть общий список.",
            ),
            "Действует в пакетном режиме с докупкой трафика. Цены задаются в разделе «Доплаты за трафик».",
        ),
        reply_markup=build_cancel_config_kb(tariff_id),
    )
    await remember_menu(callback.message, state)


@router.message(TariffConfigState.entering_traffic_packs, IsAdminFilter())
@router.message(TariffConfigState.entering_traffic, IsAdminFilter())
async def save_traffic_config(message: Message, state: FSMContext, session: AsyncSession):
    respond = await menu_response(message, state)
    data = await state.get_data()
    tariff_id = data["tariff_id"]
    raw_text = (message.text or "").strip()
    packs = await state.get_state() == TariffConfigState.entering_traffic_packs.state
    tariff = await session.get(Tariff, tariff_id)
    if not tariff:
        await respond(menu_text("Конфигуратор", "❌ Тариф не найден."))
        await state.clear()
        return

    values = None
    if raw_text.lower() != ("авто" if packs else "0"):
        try:
            values = sorted({int(part) for part in re.split(r"[,\s]+", raw_text) if part})
            if not values or values[0] < 0 or (packs and (values[0] == 0 or values[-1] > 2147483647)):
                raise ValueError
        except ValueError:
            await respond(
                menu_text(
                    "Некорректные значения",
                    "Введите целые числа больше нуля или «авто»." if packs else "Введите целые числа от нуля.",
                    quote("Например, <code>100 200 300</code>"),
                ),
                reply_markup=build_cancel_config_kb(tariff_id),
            )
            return
    if packs:
        tariff.traffic_addon_options_gb = values
    else:
        tariff.traffic_options_gb = values

    tariff.updated_at = datetime.utcnow()

    await state.set_state(TariffConfigState.choosing_section)

    text = build_config_summary_text(tariff)
    await respond(text=text, reply_markup=build_config_menu_kb(tariff_id))
