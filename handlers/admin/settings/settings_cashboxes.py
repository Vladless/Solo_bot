from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from sqlalchemy.ext.asyncio import AsyncSession

from core.bootstrap import PAYMENTS_CONFIG, update_payments_config
from core.settings.payment_limits import payment_bounds, rubles, update_payment_limit
from core.settings.providers_order_config import update_providers_order
from filters.admin import IsAdminFilter, get_admin_context
from handlers.menu_dialog import menu_response, remember_menu
from services.payments.providers import PROVIDERS_BASE, _get_effective_order
from settings import config as settings_config
from settings.buttons import BACK

from ..panel.headers import menu_text, quote
from ..panel.keyboard import AdminPanelCallback
from .keyboard import (
    PAYMENT_PROVIDER_TITLES,
    build_providers_order_kb,
    build_settings_cashbox_kb,
    build_settings_cashboxes_kb,
)
from .settings_config import PAYMENT_CASHBOX_GROUPS, PAYMENT_CASHBOX_TITLES
from .settings_kassai import show_kassai_settings
from .settings_overpay import show_overpay_settings
from .settings_payhot import show_payhot_settings
from .settings_yookassa import show_yookassa_settings


PAYMENT_CASHBOXES_SETTINGS_HINT = "Выберите кассу, чтобы настроить её способы оплаты и параметры."
PAYMENT_CASHBOXES_SETTINGS_TITLE = "Кассы"
PAYMENT_CASHBOX_NOT_FOUND = "Неизвестная касса."
PAYMENT_CASHBOX_SETTINGS_HINT = "Способы оплаты включаются независимо и применяются в боте и на сайте."
SETTING_UPDATED = "Настройка обновлена."


router = Router(name="admin_settings_cashboxes")
router.callback_query.filter(IsAdminFilter())
router.message.filter(IsAdminFilter())


class CashboxLimitState(StatesGroup):
    amount = State()


def _back_to_cashbox(provider: str) -> InlineKeyboardMarkup:
    """Возвращает к настройкам выбранной кассы."""
    index = next(i for i, group in enumerate(PAYMENT_CASHBOX_GROUPS.values(), 1) if provider in group)
    button = InlineKeyboardButton(
        text=BACK, callback_data=AdminPanelCallback(action="settings_cashbox", page=index).pack()
    )
    return InlineKeyboardMarkup(inline_keyboard=[[button]])


async def _can_edit_limit(event: CallbackQuery | Message, provider: str) -> bool:
    """Учитывает ограничения прав на управление автоплатежами."""
    if not event.from_user or provider not in PAYMENT_PROVIDER_TITLES:
        return False
    if not provider.endswith("_AUTOPAY"):
        return True
    _, is_super, _ = await get_admin_context(event.from_user.id, fresh=True)
    return is_super


@router.callback_query(AdminPanelCallback.filter(F.action.in_({"settings_cashbox_min", "settings_cashbox_max"})))
async def edit_cashbox_limit(callback: CallbackQuery, callback_data: AdminPanelCallback, state: FSMContext) -> None:
    """Запрашивает одну границу для конкретного способа оплаты."""
    keys = list(PAYMENT_PROVIDER_TITLES)
    if not 1 <= callback_data.page <= len(keys):
        await callback.answer(PAYMENT_CASHBOX_NOT_FOUND, show_alert=True)
        return
    provider = keys[callback_data.page - 1]
    if not await _can_edit_limit(callback, provider):
        await callback.answer("Недостаточно прав.", show_alert=True)
        return
    field = callback_data.action.rsplit("_", 1)[1]
    low, high = payment_bounds(provider)
    current = low if field == "min" else high
    label = "Минимальный платёж" if field == "min" else "Максимальный платёж"
    await state.clear()
    await state.set_state(CashboxLimitState.amount)
    await state.update_data(limit_provider=provider, limit_field=field)
    await callback.message.edit_text(
        menu_text(
            PAYMENT_PROVIDER_TITLES[provider],
            f"{label} · {rubles(current) if current else 'без ограничения'}",
            quote(
                "Введите сумму в рублях. Граница включается в диапазон. Отправьте 0, чтобы вернуть исходное значение. Ограничения самой кассы сохраняются."
            ),
        ),
        reply_markup=_back_to_cashbox(provider),
    )
    await callback.answer()
    await remember_menu(callback.message, state)


@router.message(CashboxLimitState.amount)
async def save_cashbox_limit(message: Message, state: FSMContext, session: AsyncSession) -> None:
    """Сохраняет сумму и показывает действующие границы."""
    respond = await menu_response(message, state)
    data = await state.get_data()
    provider = data.get("limit_provider")
    if not await _can_edit_limit(message, provider):
        await state.clear()
        await respond("Недостаточно прав.")
        return
    try:
        await update_payment_limit(session, provider, data.get("limit_field"), message.text or "")
    except ValueError as exc:
        await respond(str(exc), reply_markup=_back_to_cashbox(provider))
        return
    await state.clear()
    low, high = payment_bounds(provider)
    await respond(
        menu_text(
            PAYMENT_PROVIDER_TITLES[provider],
            SETTING_UPDATED,
            f"Минимальный платёж · {rubles(low) if low else 'нет'}\nМаксимальный платёж · {rubles(high) if high else 'нет'}",
        ),
        reply_markup=_back_to_cashbox(provider),
    )


async def load_payment_providers_settings() -> dict[str, bool]:
    config = PAYMENTS_CONFIG or {}
    return {k: bool(config.get(k, False)) for k in PAYMENT_PROVIDER_TITLES.keys()}


def _get_sorted_provider_names() -> list[str]:
    """Возвращает все провайдеры, отсортированные по текущему порядку."""
    all_names = list(PROVIDERS_BASE.keys())
    return sorted(
        all_names,
        key=lambda n: _get_effective_order(n, PROVIDERS_BASE.get(n, {})),
    )


@router.callback_query(AdminPanelCallback.filter(F.action == "settings_cashboxes"))
async def open_settings_cashboxes_menu(callback: CallbackQuery, state: FSMContext) -> None:
    """Открывает список касс и сбрасывает ввод параметров."""
    await state.clear()
    providers_state = await load_payment_providers_settings()
    text = menu_text(
        PAYMENT_CASHBOXES_SETTINGS_TITLE,
        quote(PAYMENT_CASHBOXES_SETTINGS_HINT),
    )
    await callback.message.edit_text(text=text, reply_markup=build_settings_cashboxes_kb(providers_state))
    await callback.answer()


async def show_cashbox_settings(callback: CallbackQuery, cashbox: str) -> None:
    """Показывает настройки выбранной платёжной системы."""
    if cashbox == "YOOKASSA":
        await show_yookassa_settings(callback)
        return
    if cashbox == "KASSAI":
        await show_kassai_settings(callback)
        return
    if cashbox == "PAYHOT":
        await show_payhot_settings(callback)
        return
    if cashbox == "OVERPAY":
        await show_overpay_settings(callback)
        return
    text = menu_text(PAYMENT_CASHBOX_TITLES[cashbox], quote(PAYMENT_CASHBOX_SETTINGS_HINT))
    keyboard = build_settings_cashbox_kb(cashbox, await load_payment_providers_settings())
    await callback.message.edit_text(text=text, reply_markup=keyboard)


@router.callback_query(AdminPanelCallback.filter(F.action == "settings_cashbox"))
async def open_cashbox_settings(callback: CallbackQuery, callback_data: AdminPanelCallback, state: FSMContext) -> None:
    """Открывает настройки кассы без изменения её состояния."""
    cashboxes = list(PAYMENT_CASHBOX_GROUPS)
    if not 1 <= callback_data.page <= len(cashboxes):
        await callback.answer(PAYMENT_CASHBOX_NOT_FOUND, show_alert=True)
        return
    await state.clear()
    await show_cashbox_settings(callback, cashboxes[callback_data.page - 1])
    await callback.answer()


@router.callback_query(AdminPanelCallback.filter(F.action == "settings_cashbox_toggle"), flags={"popup": True})
async def toggle_cashbox_setting(
    callback: CallbackQuery,
    callback_data: AdminPanelCallback,
    session: AsyncSession,
    state: FSMContext,
) -> None:
    keys = list(PAYMENT_PROVIDER_TITLES.keys())
    index = callback_data.page

    if not 1 <= index <= len(keys):
        await callback.answer(PAYMENT_CASHBOX_NOT_FOUND, show_alert=True)
        return

    provider_code = keys[index - 1]

    if provider_code in {"KASSAI_AUTOPAY", "OVERPAY_AUTOPAY", "PAYHOT_AUTOPAY"}:
        _, is_super, _ = await get_admin_context(callback.from_user.id, fresh=True)
        if not is_super:
            await callback.answer("Недостаточно прав для этого действия.", show_alert=True)
            return

    config = dict(PAYMENTS_CONFIG or {})
    current_value = bool(config.get(provider_code, False))
    if (
        provider_code == "WATA_CARDS"
        and not current_value
        and not getattr(settings_config, "WATA_CARDS_TOKEN", "").strip()
    ):
        await callback.answer(
            "Для отдельной оплаты картой укажите токен карточного терминала WATA_CARDS_TOKEN в конфигурации.",
            show_alert=True,
        )
        return
    config[provider_code] = not current_value

    await update_payments_config(
        session,
        config,
    )

    await state.clear()
    cashbox = next(name for name, providers in PAYMENT_CASHBOX_GROUPS.items() if provider_code in providers)
    await show_cashbox_settings(callback, cashbox)
    await callback.answer(SETTING_UPDATED)


@router.callback_query(AdminPanelCallback.filter(F.action == "settings_providers_order"))
async def open_providers_order_menu(callback: CallbackQuery, session: AsyncSession) -> None:
    sorted_names = _get_sorted_provider_names()
    markup = build_providers_order_kb(sorted_names)
    text = menu_text(
        "Порядок касс", "⬆️ поднять выше, ⬇️ опустить ниже.", "Порядок виден в меню оплаты и в быстром сценарии."
    )
    await callback.message.edit_text(text=text, reply_markup=markup)
    await callback.answer()


@router.callback_query(AdminPanelCallback.filter(F.action == "settings_order_up"), flags={"popup": True})
async def move_provider_up(
    callback: CallbackQuery,
    callback_data: AdminPanelCallback,
    session: AsyncSession,
) -> None:
    sorted_names = _get_sorted_provider_names()
    idx = callback_data.page - 1

    if idx <= 0:
        await callback.answer("Уже на первом месте", show_alert=False)
        return

    if idx >= len(sorted_names):
        await callback.answer("Неизвестная касса", show_alert=True)
        return

    sorted_names[idx], sorted_names[idx - 1] = sorted_names[idx - 1], sorted_names[idx]

    new_order = {name: (i + 1) * 10 for i, name in enumerate(sorted_names)}
    await update_providers_order(session, new_order)

    await callback.message.edit_reply_markup(
        reply_markup=build_providers_order_kb(sorted_names),
    )
    await callback.answer(menu_text("Кассы", "✅ Перемещено выше"))


@router.callback_query(AdminPanelCallback.filter(F.action == "settings_order_down"), flags={"popup": True})
async def move_provider_down(
    callback: CallbackQuery,
    callback_data: AdminPanelCallback,
    session: AsyncSession,
) -> None:
    sorted_names = _get_sorted_provider_names()
    idx = callback_data.page - 1

    if idx >= len(sorted_names) - 1:
        await callback.answer("Уже на последнем месте", show_alert=False)
        return

    if idx < 0:
        await callback.answer("Неизвестная касса", show_alert=True)
        return

    sorted_names[idx], sorted_names[idx + 1] = sorted_names[idx + 1], sorted_names[idx]

    new_order = {name: (i + 1) * 10 for i, name in enumerate(sorted_names)}
    await update_providers_order(session, new_order)

    await callback.message.edit_reply_markup(
        reply_markup=build_providers_order_kb(sorted_names),
    )
    await callback.answer(menu_text("Кассы", "✅ Перемещено ниже"))


@router.callback_query(AdminPanelCallback.filter(F.action == "settings_order_reset"))
async def reset_providers_order(callback: CallbackQuery, session: AsyncSession) -> None:
    await update_providers_order(session, {})

    sorted_names = _get_sorted_provider_names()
    await callback.message.edit_reply_markup(
        reply_markup=build_providers_order_kb(sorted_names),
    )
    await callback.answer(menu_text("Кассы", "✅ Порядок сброшен на дефолтный"))
