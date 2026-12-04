from datetime import datetime
from zoneinfo import ZoneInfo

from core.settings.money_config import CashbackQuote, cashback_quote
from settings import texts


_OPERATIONS = {
    "balance_topup": "за пополнение баланса",
    "tariff_purchase": "за покупку тарифа",
    "key_renewal": "за продление",
    "gift_create": "за покупку подарка",
    "key_addons": "за докупку опций",
    "tariff_switch": "за смену тарифа",
}
_MOSCOW = ZoneInfo("Europe/Moscow")


def _amount(value: float) -> str:
    """Форматирует денежную сумму или ставку для Telegram."""
    return f"{value:,}".removesuffix(".0").replace(",", " ").replace(".", ",")


def _date(value: datetime) -> str:
    """Показывает московское время границы акции."""
    local = value.astimezone(_MOSCOW)
    precision = "%H:%M:%S" if local.second or local.microsecond else "%H:%M"
    return local.strftime(f"%d.%m.%Y {precision} МСК")


def _schedule(quote: CashbackQuote) -> str:
    """Показывает клиенту доступность ставки и её ближайшую границу."""
    if quote.status == "expired":
        return getattr(texts, "CASHBACK_OFFER_ENDED", "Акция завершилась {date}.").format(date=_date(quote.ends_at))
    terms = []
    if quote.status == "upcoming":
        terms.append(getattr(texts, "CASHBACK_OFFER_START", "с {date}").format(date=_date(quote.starts_at)))
    if quote.ends_at is not None:
        terms.append(getattr(texts, "CASHBACK_OFFER_END", "до {date}").format(date=_date(quote.ends_at)))
    if not terms:
        return ""
    template = getattr(texts, "CASHBACK_OFFER_ACTIVE", "Акция действует {schedule}.")
    return template.format(schedule=" ".join(terms))


def _new_recipient_rule() -> str:
    """Поясняет отправителю условие первой регистрации."""
    return getattr(
        texts, "CASHBACK_GIFT_NEW_RULE",
        "Отправитель получит кэшбек, когда получатель впервые зарегистрируется по ссылке этого подарка и активирует его.",
    )


def cashback_rules(operation: str) -> str:
    """Показывает условия выбранной операции до ввода суммы."""
    quote = cashback_quote(operation, 0)
    if quote.status == "disabled":
        return ""
    line = f"{_OPERATIONS[operation]} — {_amount(quote.configured_rate)}%."
    schedule = _schedule(quote)
    if schedule:
        line += " " + schedule
    if quote.status in {"upcoming", "expired"}:
        line += " " + getattr(texts, "CASHBACK_INACTIVE_NOW", "Сейчас 0 ₽.")
    if quote.new_recipient_only:
        line += " " + _new_recipient_rule()
    template = getattr(texts, "CASHBACK_ACTIVE_RULES", "Кэшбек на баланс\n{rules}")
    return template.format(rules=line)


def cashback_amount_label(label: str, operation: str, amount: float) -> str:
    """Добавляет к цене на кнопке сумму кэшбэка по текущей ставке."""
    quote = cashback_quote(operation, amount)
    if quote.status != "active":
        return label
    template = getattr(texts, "CASHBACK_AMOUNT_LABEL", "{label} · кэшбек {reward} ₽")
    return template.format(label=label, reward=_amount(quote.reward_rub))


def cashback_preview(operation: str, amount: float, *, topup_rub: float | None = None) -> str:
    """Показывает базу, ставку и ожидаемый бонус за выбранное действие."""
    if operation not in _OPERATIONS:
        return ""
    quote = cashback_quote(operation, amount)
    if quote.mode == "payments" and operation != "balance_topup":
        if topup_rub is None or topup_rub <= 0:
            return ""
        operation, amount = "balance_topup", topup_rub
        quote = cashback_quote(operation, amount)
    if quote.status == "disabled":
        return ""
    schedule = _schedule(quote)
    if quote.status in {"upcoming", "expired"}:
        template = getattr(
            texts, "CASHBACK_OUTSIDE_OFFER", "Сейчас кэшбек {operation} — 0 ₽. Ставка акции {rate}%. {schedule}"
        )
        line = template.format(operation=_OPERATIONS[operation], rate=_amount(quote.configured_rate), schedule=schedule)
        return line + " " + _new_recipient_rule() if quote.new_recipient_only and quote.status == "upcoming" else line
    recipient = "на ваш баланс как отправителя" if operation == "gift_create" else "на ваш баланс"
    template = getattr(
        texts, "CASHBACK_PURCHASE_PREVIEW",
        "По текущей ставке {rate}% от {base} ₽ кэшбек {operation} составит <b>{reward} ₽</b> {recipient}.",
    )
    line = template.format(
        operation=_OPERATIONS[operation], recipient=recipient, base=_amount(max(0, amount)),
        rate=_amount(quote.rate), reward=_amount(quote.reward_rub),
    )
    if quote.new_recipient_only:
        line += " " + _new_recipient_rule()
    if amount > 0 and quote.reward_rub == 0:
        line += " " + getattr(texts, "CASHBACK_ROUNDING", "Сумма округляется до целого рубля.")
    if schedule:
        line += " " + schedule + " " + getattr(texts, "CASHBACK_OFFER_PAYMENT_TIME", "Ставка определяется при обработке оплаты.")
    return line


def with_cashback(
    text: str, operation: str, amount: float | None = None, *, topup_rub: float | None = None
) -> str:
    """Дополняет экран оплаты условиями или предварительным расчётом кэшбэка."""
    preview = (
        cashback_preview(operation, amount, topup_rub=topup_rub)
        if amount is not None else cashback_rules(operation)
    )
    return f"{text}\n\n{preview}" if preview else text


def gift_cashback_label(status: str, reward: int) -> str:
    """Показывает обещанный кэшбэк либо результат активации."""
    labels = {
        "credited": ("CASHBACK_GIFT_RECEIPT", "На ваш баланс начислен кэшбек за подарок — <b>{reward} ₽</b>."),
        "pending": ("CASHBACK_GIFT_PENDING", "Кэшбек <b>{reward} ₽</b> поступит на ваш баланс, когда новый получатель зарегистрируется по ссылке этого подарка и активирует его."),
        "ineligible": ("CASHBACK_GIFT_INELIGIBLE", "Кэшбек не начислен. Получатель уже был зарегистрирован или пришёл по другой ссылке."),
        "expired": ("CASHBACK_GIFT_EXPIRED", "Срок активации истёк. Кэшбек не начислен."),
    }
    key, fallback = labels[status]
    return getattr(texts, key, fallback).format(reward=_amount(reward))


def gift_cashback_receipt(text: str, reward: int | None, pending: int | None = None) -> str:
    """Добавляет в карточку подарка результат расчёта бонуса."""
    if pending and pending > 0:
        label = gift_cashback_label("pending", pending)
    elif reward is None:
        return text
    elif reward > 0:
        label = gift_cashback_label("credited", reward)
    else:
        label = getattr(texts, "CASHBACK_GIFT_RECEIPT_ZERO", "Кэшбек за этот подарок — 0 ₽.")
    return f"{text}\n\n{label}"
