from decimal import Decimal, InvalidOperation

from core.settings.payment_limits import payment_bounds, rubles
from services.payments.providers import PROVIDERS_BASE
from services.payments.yookassa.amounts import YOOKASSA_METHODS, YOOKASSA_PROVIDERS, quote_yookassa_amount
from settings import texts


def payment_limit_error(provider: str, amount_rub, *, currency: str = "RUB") -> str | None:
    """Проверяет сумму внешнего счёта после списания баланса и применения скидок."""
    if provider == "YOOKASSA_AUTOPAY_WEB":
        provider = "YOOKASSA_AUTOPAY"
    if provider not in PROVIDERS_BASE or amount_rub is None:
        return None
    low, high = payment_bounds(provider)
    if currency.upper() != "RUB":
        return "Укажите сумму в рублях." if low or high else None
    try:
        amount = Decimal(str(amount_rub))
        if not amount.is_finite() or amount <= 0:
            return "Некорректная сумма платежа."
        if PROVIDERS_BASE[provider].get("whole_rubles_only") and amount != amount.to_integral_value():
            return getattr(texts, "PAYMENT_WHOLE_RUBLES", "Этот способ принимает только целые рубли.")
        if provider in YOOKASSA_PROVIDERS:
            amount = quote_yookassa_amount(amount, method=YOOKASSA_METHODS.get(provider, "ordinary")).gross
    except (InvalidOperation, ValueError):
        return "Некорректная сумма платежа."
    if amount < low:
        return getattr(texts, "PAYMENT_TOO_SMALL", "Минимальный платёж для этого способа — {amount}.").format(
            amount=rubles(low)
        )
    if high is not None and amount > high:
        return getattr(texts, "PAYMENT_TOO_LARGE", "Максимальный платёж для этого способа — {amount}.").format(
            amount=rubles(high)
        )
    return None


def provider_label(provider: str, title: str) -> str:
    """Добавляет диапазон к выбору способа до ввода суммы."""
    low, high = payment_bounds(provider)
    if low and high:
        return f"{title} · {rubles(low).removesuffix(' ₽')}–{rubles(high)}"
    if low:
        return f"{title} · от {rubles(low)}"
    if high:
        return f"{title} · до {rubles(high)}"
    return title
