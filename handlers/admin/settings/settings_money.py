from datetime import datetime
from html import escape
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from sqlalchemy.ext.asyncio import AsyncSession

from core.bootstrap import MONEY_CONFIG, update_money_config
from core.settings.money_config import CASHBACK_RATE_FIELDS, CASHBACK_WINDOW_FIELDS, cashback_quote
from filters.admin import IsAdminFilter
from settings.buttons import BACK

from ..panel.headers import menu_text, note, quote, section
from ..panel.keyboard import AdminPanelCallback
from .keyboard import MONEY_FIELDS, build_settings_money_kb
from .settings_config import GIFT_CASHBACK_RULE_TITLES, REFERRAL_NEW_CLIENT_SOURCE_TITLES, REFERRAL_RATE_TITLES
from .settings_descriptions import (
    GIFT_CASHBACK_RULE_HINTS,
    MONEY_SETTINGS_DESCRIPTION,
    REFERRAL_NEW_CLIENT_SOURCE_HINTS,
    REFERRAL_RATE_FORMAT_HINT,
    REFERRAL_RATE_PRIORITY_HINT,
    SETTING_HINTS,
)


_MOSCOW = ZoneInfo("Europe/Moscow")
_REWARD_SETTINGS = {
    "settings_gift_rule": ("CASHBACK_GIFT_RULE", GIFT_CASHBACK_RULE_TITLES),
    "settings_referral_audience": ("REFERRAL_REWARD_NEW_ONLY", {False: "Все", True: "Только новые"}),
    "settings_referral_source": ("REFERRAL_NEW_CLIENT_SOURCE", REFERRAL_NEW_CLIENT_SOURCE_TITLES),
}

_CASHBACK_OPERATIONS = {
    "balance_topup": "за пополнение баланса",
    "tariff_purchase": "за покупку тарифа",
    "key_renewal": "за продление и автопродление",
    "gift_create": "за подарок",
    "key_addons": "за докупку опций",
}


router = Router()
router.callback_query.filter(IsAdminFilter())
router.message.filter(IsAdminFilter())


class MoneySettingsState(StatesGroup):
    waiting_value = State()
    waiting_window = State()


def cashback_span(starts_at: datetime | None, ends_at: datetime | None) -> str:
    """Форматирует границы периода по Москве."""
    bounds = [
        f"{word} {value.astimezone(_MOSCOW):%d.%m.%Y %H:%M}"
        for word, value in (("с", starts_at), ("до", ends_at))
        if value is not None
    ]
    return " ".join([*bounds, "МСК"]) if bounds else "Без ограничения по времени"


def cashback_summary(config: dict, *, at: datetime | None = None) -> str:
    """Показывает действующие ставки и получателя кэшбэка."""
    rewards = []
    schedules = []
    for operation, label in _CASHBACK_OPERATIONS.items():
        rule = cashback_quote(operation, 0, config=config, at=at)
        if rule.status == "disabled":
            continue
        recipient = GIFT_CASHBACK_RULE_HINTS[rule.gift_rule].lower() if operation == "gift_create" else "плательщику"
        percent = str(rule.configured_rate).removesuffix(".0").replace(".", ",")
        detail = f"{label} — {percent} % {recipient}"
        if rule.starts_at or rule.ends_at:
            status = {"active": "Действует", "upcoming": "Запланировано", "expired": "Завершено"}[rule.status]
            detail += f"\n{status} · {cashback_span(rule.starts_at, rule.ends_at)}"
        (rewards if rule.status == "active" else schedules).append(detail)
    if not rewards:
        rewards = ["Сейчас кэшбэк не начисляется." if schedules else "Кэшбэк выключен."]
    elif len(rewards) == 1:
        rewards[0] = f"Только {rewards[0]}."
    else:
        rewards = [reward[0].upper() + reward[1:] for reward in rewards]
    return "\n".join([*rewards, *(item[0].upper() + item[1:] for item in schedules)])


@router.callback_query(AdminPanelCallback.filter(F.action == "settings_money"))
async def open_settings_money(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await callback.message.edit_text(
        menu_text("Деньги", MONEY_SETTINGS_DESCRIPTION), reply_markup=build_settings_money_kb(MONEY_CONFIG)
    )
    await callback.answer()


def _cashback_screen(description: str = "Выберите операции, ставку и период начисления.") -> str:
    """Собирает описание и действующие условия кэшбэка."""
    return menu_text(
        "Кэшбэк",
        description,
        note("Действующее правило", cashback_summary(MONEY_CONFIG)),
        quote(
            "Процент считается от списанной суммы после скидок. Условия для подарка фиксируются при оплате."
            if MONEY_CONFIG.get("CASHBACK_MODE") == "purchases"
            else "Процент считается от суммы успешного внешнего пополнения баланса."
        ),
    )


@router.callback_query(AdminPanelCallback.filter(F.action == "settings_cashback"))
async def open_settings_cashback(callback: CallbackQuery, state: FSMContext) -> None:
    """Открывает настройки кэшбэка."""
    await state.clear()
    await callback.message.edit_text(
        _cashback_screen(), reply_markup=build_settings_money_kb(MONEY_CONFIG, cashback=True)
    )
    await callback.answer()


@router.callback_query(AdminPanelCallback.filter(F.action == "settings_money_edit"), flags={"popup": True})
async def edit_money_field_start(
    callback: CallbackQuery,
    callback_data: AdminPanelCallback,
    state: FSMContext,
) -> None:
    index = callback_data.page
    keys = list(MONEY_FIELDS.keys())

    if index is None or index < 1 or index > len(keys):
        await callback.answer("Некорректное поле", show_alert=True)
        return

    key = keys[index - 1]
    back_action = "settings_cashback" if key.startswith("CASHBACK") else "settings_money"
    back_button = InlineKeyboardButton(text=BACK, callback_data=AdminPanelCallback(action=back_action).pack())
    for action, (field, choices) in _REWARD_SETTINGS.items():
        if key != field:
            continue
        await state.clear()
        current = MONEY_CONFIG.get(key, next(iter(choices)))
        rows = [
            [
                InlineKeyboardButton(
                    text=f"✅ {label}" if value == current else label,
                    callback_data=AdminPanelCallback(action=action, page=page).pack(),
                )
            ]
            for page, (value, label) in enumerate(choices.items(), 1)
        ]
        rows.append([back_button])
        paragraphs = []
        if key == "CASHBACK_GIFT_RULE":
            paragraphs.extend(f"<b>{label}</b>\n{GIFT_CASHBACK_RULE_HINTS[value]}" for value, label in choices.items())
            if not cashback_quote("gift_create", 0).configured_rate:
                paragraphs.append("Ставка за подарок — 0 %. Чтобы начислять кэшбэк за новые покупки, задайте процент.")
        elif key == "REFERRAL_NEW_CLIENT_SOURCE":
            paragraphs.extend(
                f"<b>{label}</b>\n{REFERRAL_NEW_CLIENT_SOURCE_HINTS[value]}" for value, label in choices.items()
            )
        paragraphs.append(SETTING_HINTS[key])
        await callback.message.edit_text(
            menu_text(MONEY_FIELDS[key], *paragraphs), reply_markup=InlineKeyboardMarkup(inline_keyboard=rows)
        )
        await callback.answer()
        return
    if key == "CASHBACK_MODE":
        await state.clear()
        modes = (("payments", "За пополнения"), ("purchases", "За покупки"))
        rows = []
        previews = []
        for page, (mode, label) in enumerate(modes, start=1):
            selected = MONEY_CONFIG.get(key, "payments") == mode
            previews.append(note(label, cashback_summary({**MONEY_CONFIG, key: mode})))
            rows.append([
                InlineKeyboardButton(
                    text=f"✅ {label}" if selected else label,
                    callback_data=AdminPanelCallback(action="settings_money_cashback_set", page=page).pack(),
                )
            ])
        rows.append([back_button])
        await callback.message.edit_text(
            menu_text("Начислять кэшбэк", "Выбор сразу изменит режим начисления.", *previews),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        )
        await callback.answer()
        return
    await state.set_state(MoneySettingsState.waiting_value)
    await state.update_data(money_field_key=key)

    if key == "FX_MARKUP":
        text = menu_text("Наценка FX", "Пришлите процент.", quote("Например: 0, 3.5, 10"))
    elif key == "RUB_TO_USD":
        text = menu_text("Курс USD/RUB", "Пришлите число.", quote("Например: 100\n<code>0</code> — брать курс ЦБ РФ."))
    elif key in REFERRAL_RATE_TITLES:
        text = menu_text(
            MONEY_FIELDS[key],
            SETTING_HINTS[key],
            note("Текущие ставки", escape(str(MONEY_CONFIG.get(key) or "Общие ставки"))),
            REFERRAL_RATE_FORMAT_HINT,
            REFERRAL_RATE_PRIORITY_HINT,
            "Чтобы вернуть общие ставки на всех уровнях, пришлите <code>*</code>.",
        )
    elif key in CASHBACK_RATE_FIELDS.values():
        operation = next(name for name, field in CASHBACK_RATE_FIELDS.items() if field == key)
        rule = cashback_quote(operation, 0)
        text = menu_text(
            MONEY_FIELDS[key],
            "Пришлите процент от 0 до 100. Ноль отключает начисление за эту операцию.",
            note("Период начисления", cashback_span(rule.starts_at, rule.ends_at)),
            note("Сейчас действует", cashback_summary(MONEY_CONFIG)),
        )
    else:
        text = menu_text("Новое значение", "Пришлите значение.")

    keyboard = InlineKeyboardMarkup(inline_keyboard=[[back_button]])
    if key in CASHBACK_RATE_FIELDS.values():
        keyboard.inline_keyboard.insert(
            0,
            [
                InlineKeyboardButton(
                    text="Изменить период",
                    callback_data=AdminPanelCallback(action="settings_cashback_window", page=index).pack(),
                )
            ],
        )

    await callback.message.edit_text(text=text, reply_markup=keyboard)
    await callback.answer()


@router.callback_query(AdminPanelCallback.filter(F.action == "settings_cashback_window"))
async def edit_cashback_window(callback: CallbackQuery, callback_data: AdminPanelCallback, state: FSMContext) -> None:
    index = callback_data.page or 0
    keys = list(MONEY_FIELDS)
    field = keys[index - 1] if 1 <= index <= len(keys) else None
    operation = next((name for name, key in CASHBACK_RATE_FIELDS.items() if key == field), None)
    if operation is None:
        await callback.answer("Некорректная категория", show_alert=True)
        return
    await state.set_state(MoneySettingsState.waiting_window)
    await state.update_data(cashback_operation=operation)
    rule = cashback_quote(operation, 0)
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=BACK, callback_data=AdminPanelCallback(action="settings_money_edit", page=index).pack()
                )
            ]
        ]
    )
    await callback.message.edit_text(
        menu_text(
            f"Период · {MONEY_FIELDS[field].removesuffix(' (%)')}",
            cashback_span(rule.starts_at, rule.ends_at),
            "Пришлите начало и окончание на двух строках по московскому времени. Начало включительно, окончание исключительно.",
            "Для открытой границы укажите «-». Две строки с «-» снимают оба ограничения.",
            quote("Пример\n<code>01.12.2026 10:00\n05.12.2026 18:00</code>"),
        ),
        reply_markup=keyboard,
    )
    await callback.answer()


@router.message(MoneySettingsState.waiting_window)
async def save_cashback_window(message: Message, state: FSMContext, session: AsyncSession) -> None:
    operation = (await state.get_data()).get("cashback_operation")
    if operation not in CASHBACK_WINDOW_FIELDS:
        await state.clear()
        return
    lines = (message.text or "").strip().splitlines()
    if len(lines) != 2:
        await message.answer("Пришлите две строки. В каждой укажите ДД.ММ.ГГГГ ЧЧ:ММ или «-».")
        return
    try:
        values = [
            ""
            if line.strip() == "-"
            else datetime.strptime(line.strip(), "%d.%m.%Y %H:%M").replace(tzinfo=_MOSCOW).isoformat()
            for line in lines
        ]
    except ValueError:
        await message.answer("Проверьте даты. Формат каждой строки — ДД.ММ.ГГГГ ЧЧ:ММ или «-».")
        return
    try:
        await update_money_config(session, dict(zip(CASHBACK_WINDOW_FIELDS[operation], values, strict=True)))
    except ValueError as exc:
        await message.answer(escape(str(exc)))
        return
    await state.clear()
    await message.answer(
        _cashback_screen("Период сохранён."),
        reply_markup=build_settings_money_kb(MONEY_CONFIG, cashback=True),
    )


@router.callback_query(AdminPanelCallback.filter(F.action.in_(tuple(_REWARD_SETTINGS))))
async def set_reward_rule(
    callback: CallbackQuery, callback_data: AdminPanelCallback, state: FSMContext, session: AsyncSession
) -> None:
    """Сохраняет правило для подарка или аудиторию реферального бонуса."""
    key, choices = _REWARD_SETTINGS[callback_data.action]
    page = callback_data.page or 0
    if not 1 <= page <= len(choices):
        await callback.answer("Некорректный выбор", show_alert=True)
        return
    await update_money_config(session, {key: list(choices)[page - 1]})
    if key == "CASHBACK_GIFT_RULE":
        await open_settings_cashback(callback, state)
    else:
        await open_settings_money(callback, state)


@router.callback_query(AdminPanelCallback.filter(F.action == "settings_money_cashback_set"))
async def set_cashback_mode(
    callback: CallbackQuery, callback_data: AdminPanelCallback, state: FSMContext, session: AsyncSession
) -> None:
    mode = {1: "payments", 2: "purchases"}.get(callback_data.page)
    if mode is None:
        await callback.answer("Некорректный режим", show_alert=True)
        return
    await update_money_config(session, {"CASHBACK_MODE": mode})
    await open_settings_cashback(callback, state)


@router.message(MoneySettingsState.waiting_value)
async def edit_money_field_save(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
) -> None:
    data = await state.get_data()
    key = data.get("money_field_key")

    if not key:
        await state.clear()
        await message.answer(
            menu_text("Деньги", "Ошибка состояния, попробуйте ещё раз."),
            reply_markup=build_settings_money_kb(MONEY_CONFIG),
        )
        return

    raw = (message.text or "").strip()

    if key in REFERRAL_RATE_TITLES:
        if not raw:
            await message.answer("Пришлите ставки текстом или * для возврата к общим ставкам.")
            return
        value = "" if raw == "*" else raw
    elif key in CASHBACK_RATE_FIELDS.values():
        value = raw.replace(",", ".")
    elif key == "FX_MARKUP":
        try:
            value_float = float(raw.replace(",", "."))
        except ValueError:
            await message.answer(menu_text("Деньги", "Некорректное число. Введите, например, 0, 3.5 или 10."))
            return

        value = value_float
    elif key == "RUB_TO_USD":
        try:
            value_float = float(raw.replace(",", "."))
        except ValueError:
            await message.answer(menu_text("Деньги", "Некорректное число. Введите, например, 90 или 100."))
            return

        if value_float <= 0:
            value = False
        else:
            value = value_float
    else:
        value = raw

    try:
        await update_money_config(session, {key: value})
    except ValueError as exc:
        await message.answer(menu_text("Кэшбэк" if key.startswith("CASHBACK") else "Деньги", escape(str(exc))))
        return
    await state.clear()

    cashback = key.startswith("CASHBACK")
    await message.answer(
        _cashback_screen("Настройки сохранены.") if cashback else menu_text("Деньги", "Настройки сохранены."),
        reply_markup=build_settings_money_kb(MONEY_CONFIG, cashback=cashback),
    )


@router.callback_query(AdminPanelCallback.filter(F.action == "settings_money_currency"))
async def open_currency_mode_menu(callback: CallbackQuery) -> None:
    money_config = MONEY_CONFIG
    mode = str(money_config.get("CURRENCY_MODE") or "RUB").upper()

    if mode not in ("RUB", "USD", "RUB+USD", "RUB+USD_ONE_SCREEN"):
        mode = "RUB"

    text = menu_text(
        "Режим валют",
        "В какой валюте клиент видит цены.",
        section(
            "💱 Режимы",
            "RUB: только рубли",
            "USD: только доллары",
            "RUB+USD: выбор валюты",
            "Экран: все кассы сразу",
        ),
    )

    rub_checked = mode == "RUB"
    usd_checked = mode == "USD"
    multi_checked = mode == "RUB+USD"
    multi_one_screen_checked = mode == "RUB+USD_ONE_SCREEN"

    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=("✅ RUB" if rub_checked else "RUB"),
                    callback_data=AdminPanelCallback(action="settings_money_currency_set", page=1).pack(),
                ),
                InlineKeyboardButton(
                    text=("✅ USD" if usd_checked else "USD"),
                    callback_data=AdminPanelCallback(action="settings_money_currency_set", page=2).pack(),
                ),
            ],
            [
                InlineKeyboardButton(
                    text=("✅ RUB+USD" if multi_checked else "RUB+USD"),
                    callback_data=AdminPanelCallback(action="settings_money_currency_set", page=3).pack(),
                ),
            ],
            [
                InlineKeyboardButton(
                    text=("✅ RUB+USD (одним экраном)" if multi_one_screen_checked else "RUB+USD (одним экраном)"),
                    callback_data=AdminPanelCallback(action="settings_money_currency_set", page=4).pack(),
                ),
            ],
            [
                InlineKeyboardButton(
                    text=BACK,
                    callback_data=AdminPanelCallback(action="settings_money").pack(),
                )
            ],
        ]
    )

    await callback.message.edit_text(text=text, reply_markup=keyboard)
    await callback.answer()


@router.callback_query(AdminPanelCallback.filter(F.action == "settings_money_currency_set"), flags={"popup": True})
async def set_currency_mode(
    callback: CallbackQuery,
    callback_data: AdminPanelCallback,
    session: AsyncSession,
) -> None:
    mode_index = callback_data.page

    if mode_index not in (1, 2, 3, 4):
        await callback.answer("Некорректный выбор", show_alert=True)
        return

    if mode_index == 1:
        new_mode = "RUB"
    elif mode_index == 2:
        new_mode = "USD"
    elif mode_index == 3:
        new_mode = "RUB+USD"
    else:
        new_mode = "RUB+USD_ONE_SCREEN"

    await update_money_config(session, {"CURRENCY_MODE": new_mode})

    await open_currency_mode_menu(callback)
