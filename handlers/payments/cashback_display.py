from datetime import datetime
from zoneinfo import ZoneInfo

from core.settings.money_config import CASHBACK_RATE_FIELDS, CashbackQuote, cashback_quote
from database.models.gifts import GiftCashbackRule
from settings import texts


_MOSCOW = ZoneInfo("Europe/Moscow")


def _amount(value: float) -> str:
    """Форматирует денежную сумму или ставку для Telegram."""
    return f"{value:,}".removesuffix(".0").replace(",", " ").replace(".", ",")


def _date(value: datetime) -> str:
    """Показывает московское время границы акции."""
    local = value.astimezone(_MOSCOW)
    precision = "%H:%M:%S" if local.second or local.microsecond else "%H:%M"
    return texts.CASHBACK_OFFER_DATETIME.format(date=local.strftime("%d.%m.%Y"), time=local.strftime(precision))


def _schedule(quote: CashbackQuote) -> str:
    """Показывает клиенту доступность ставки и её ближайшую границу."""
    if quote.status == "expired":
        return texts.CASHBACK_OFFER_ENDED.format(date=_date(quote.ends_at))
    terms = []
    if quote.status == "upcoming":
        terms.append(texts.CASHBACK_OFFER_START.format(date=_date(quote.starts_at)))
    if quote.ends_at is not None:
        terms.append(texts.CASHBACK_OFFER_END.format(date=_date(quote.ends_at)))
    if not terms:
        return ""
    return texts.CASHBACK_OFFER_ACTIVE.format(schedule=" ".join(terms))


def _gift_condition(operation: str, quote: CashbackQuote) -> str:
    """Возвращает условие начисления отправителю оплаченного подарка."""
    if operation != "gift_create" or quote.status == "expired":
        return ""
    if quote.gift_rule == "activation":
        return texts.CASHBACK_GIFT_ACTIVATION_RULE
    if quote.gift_rule == "new_activation":
        return texts.CASHBACK_GIFT_NEW_RULE
    return getattr(texts, "CASHBACK_GIFT_PURCHASE_RULE", "")


def cashback_rules(operation: str) -> str:
    """Показывает условия выбранной операции до ввода суммы."""
    quote = cashback_quote(operation, 0)
    if quote.status == "disabled":
        return ""
    label = texts.CASHBACK_OPERATION_LABELS.get(operation)
    if label is None:
        return ""
    line = texts.CASHBACK_RULE_RATE.format(operation=label, rate=_amount(quote.configured_rate))
    schedule = _schedule(quote)
    if schedule:
        line += " " + schedule
    if quote.status in {"upcoming", "expired"}:
        line += " " + texts.CASHBACK_INACTIVE_NOW
    if condition := _gift_condition(operation, quote):
        line += " " + condition
    return texts.CASHBACK_ACTIVE_RULES.format(rules=line)


def cashback_amount_label(label: str, operation: str, amount: float) -> str:
    """Добавляет к цене на кнопке сумму кэшбэка по текущей ставке."""
    quote = cashback_quote(operation, amount)
    if quote.status != "active":
        return label
    return texts.CASHBACK_AMOUNT_LABEL.format(label=label, reward=_amount(quote.reward_rub))


def cashback_preview(operation: str, amount: float, *, topup_rub: float | None = None) -> str:
    """Показывает базу, ставку и ожидаемый бонус за выбранное действие."""
    if operation != "tariff_switch" and operation not in CASHBACK_RATE_FIELDS:
        return ""
    quote = cashback_quote(operation, amount)
    if quote.mode == "payments" and operation != "balance_topup":
        if topup_rub is None or topup_rub <= 0:
            return ""
        operation, amount = "balance_topup", topup_rub
        quote = cashback_quote(operation, amount)
    if quote.status == "disabled":
        return ""
    label = texts.CASHBACK_OPERATION_LABELS.get(operation)
    if label is None:
        return ""
    schedule = _schedule(quote)
    condition = _gift_condition(operation, quote)
    if quote.status in {"upcoming", "expired"}:
        line = texts.CASHBACK_OUTSIDE_OFFER.format(
            operation=label, rate=_amount(quote.configured_rate), schedule=schedule
        )
        return line + " " + condition if condition and quote.status == "upcoming" else line
    recipient = texts.CASHBACK_RECIPIENT_SENDER if operation == "gift_create" else texts.CASHBACK_RECIPIENT_BALANCE
    line = texts.CASHBACK_PURCHASE_PREVIEW.format(
        operation=label, recipient=recipient, base=_amount(max(0, amount)),
        rate=_amount(quote.rate), reward=_amount(quote.reward_rub),
    )
    if condition and quote.reward_rub > 0:
        line += " " + condition
    if amount > 0 and quote.reward_rub == 0:
        line += " " + texts.CASHBACK_ROUNDING
    if schedule:
        line += " " + schedule + " " + texts.CASHBACK_OFFER_PAYMENT_TIME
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


def gift_cashback_label(status: str, reward: int, gift_rule: GiftCashbackRule | None = None) -> str:
    """Показывает обещанный кэшбэк либо результат активации."""
    labels = {
        "credited": "CASHBACK_GIFT_RECEIPT",
        "pending": "CASHBACK_GIFT_ACTIVATION_PENDING" if gift_rule == "activation" else "CASHBACK_GIFT_PENDING",
        "ineligible": "CASHBACK_GIFT_INELIGIBLE",
        "expired": "CASHBACK_GIFT_EXPIRED",
    }
    return getattr(texts, labels[status]).format(reward=_amount(reward))


def gift_cashback_receipt(
    text: str, reward: int | None, pending: int | None = None, gift_rule: GiftCashbackRule | None = None,
) -> str:
    """Добавляет в карточку подарка результат расчёта бонуса."""
    if pending and pending > 0:
        label = gift_cashback_label("pending", pending, gift_rule)
    elif reward is None:
        return text
    elif reward > 0:
        label = gift_cashback_label("credited", reward)
    else:
        label = texts.CASHBACK_GIFT_RECEIPT_ZERO
    return f"{text}\n\n{label}"
