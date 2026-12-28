from collections.abc import Iterable

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from handlers.payments.access import balance_topup_enabled
from handlers.payments.cashback_display import cashback_amount_label
from services.payments.currency_rates import format_for_user
from services.payments.limits import payment_limit_error, provider_label
from settings.buttons import BACK, CUSTOM_AMOUNT, MAIN_MENU
from settings.config import RENEWAL_PRICES


async def reject_payment_amount(message, provider: str, amount, *, back_cb: str | None = None, respond=None) -> bool:
    """Сообщает о недопустимой сумме до создания счёта."""
    error = payment_limit_error(provider, amount)
    if not error:
        return False
    if respond is None and getattr(getattr(message, "from_user", None), "is_bot", False) is True:
        from handlers.utils import edit_or_send_message

        await edit_or_send_message(target_message=message, text=error, reply_markup=back_keyboard(back_cb or "balance"))
    elif back_cb:
        await (respond or message.answer)(error, reply_markup=back_keyboard(back_cb))
    else:
        await (respond or message.answer)(error)
    return True


async def payment_options_for_user(
    db_session,
    tg_id: int,
    language_code: str | None,
    *,
    force_currency: str | None = None,
) -> list[dict]:
    items = []
    for price_rub in RENEWAL_PRICES.values():
        txt = await format_for_user(
            db_session,
            tg_id,
            price_rub,
            language_code,
            force_currency=force_currency,
        )
        items.append({
            "text": cashback_amount_label(txt, "balance_topup", price_rub),
            "callback_data": f"amount|{int(price_rub)}",
        })
    return items


def payment_options(currency: str = "RUB") -> list[dict]:
    return [{"text": f"{price} {currency}", "callback_data": f"amount|{price}"} for price in RENEWAL_PRICES.values()]


def build_amounts_keyboard(
    *,
    prefix: str,
    pattern: str,
    provider_id: str | None = None,
    back_cb: str = "balance",
    custom_cb: str | tuple[str, str] | None = None,
    per_row: int = 2,
    opts: Iterable[dict] | None = None,
) -> InlineKeyboardMarkup:
    if back_cb == "balance" and not balance_topup_enabled():
        back_cb = "profile"
    items = list(opts) if opts is not None else payment_options()
    provider = provider_id or {
        "crypto": "CRYPTOBOT",
        "k2328": "KASSA2328",
        "heleket_crypto": "HELEKET",
        "payhot_auto": "PAYHOT_AUTOPAY",
    }.get(prefix, prefix.upper())
    items = [item for item in items if not payment_limit_error(provider, item["callback_data"].split("|")[-1])]
    b = InlineKeyboardBuilder()
    row = []
    for i, item in enumerate(items, 1):
        row.append(
            InlineKeyboardButton(
                text=item["text"],
                callback_data=pattern.format(prefix=prefix, price=item["callback_data"].split("|", 1)[-1]),
            )
        )
        if i % per_row == 0:
            b.row(*row)
            row = []
    if row:
        b.row(*row)
    if custom_cb:
        cb = custom_cb[1] if isinstance(custom_cb, tuple) else custom_cb
        b.row(InlineKeyboardButton(text=provider_label(provider, CUSTOM_AMOUNT), callback_data=cb))
    b.row(InlineKeyboardButton(text=BACK, callback_data=back_cb))
    return b.as_markup()


def parse_amount_from_callback(data: str, *, prefixes: list[str]) -> int | None:
    for p in prefixes:
        if data.startswith(f"{p}_amount|"):
            try:
                return int(data.split("|", 1)[1])
            except Exception:
                return None
        if data.startswith(f"{p}|amount|"):
            try:
                return int(data.rsplit("|", 1)[-1])
            except Exception:
                return None
        if data.startswith(f"{p}|"):
            try:
                return int(data.split("|", 1)[1])
            except Exception:
                return None
    return None


def pay_keyboard(url: str, *, pay_text: str, back_cb: str) -> InlineKeyboardMarkup:
    if back_cb == "balance" and not balance_topup_enabled():
        back_cb = "profile"
    b = InlineKeyboardBuilder()
    b.row(InlineKeyboardButton(text=pay_text, url=url))
    b.row(InlineKeyboardButton(text=BACK, callback_data=back_cb))
    return b.as_markup()


def back_keyboard(back_cb: str) -> InlineKeyboardMarkup:
    if back_cb == "balance" and not balance_topup_enabled():
        back_cb = "profile"
    b = InlineKeyboardBuilder()
    b.row(InlineKeyboardButton(text=BACK, callback_data=back_cb))
    return b.as_markup()


def balance_fallback_kb() -> InlineKeyboardMarkup:
    from settings.buttons import BALANCE

    b = InlineKeyboardBuilder()
    if balance_topup_enabled():
        b.row(InlineKeyboardButton(text=BALANCE, callback_data="balance"))
    else:
        b.row(InlineKeyboardButton(text=MAIN_MENU, callback_data="profile"))
    return b.as_markup()
