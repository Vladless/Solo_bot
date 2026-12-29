import re

from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from database.models import Setting
from database.settings_cache import settings_cache

from .runtime_sync import publish_runtime_config, register_runtime_config


_KEY = "PAYMENT_LIMITS"
PAYMENT_LIMITS: dict[str, dict[str, str]] = {}
register_runtime_config(_KEY, PAYMENT_LIMITS)
_DEFAULT_MINIMUM = {
    "KASSAI_CARDS": 50,
    "KASSAI_SBP": 10,
    "WATA_RU": 50,
    "WATA_CARDS": 10,
    "WATA_INT": 1,
    "PARITYPAY_SBP": 1,
    "PARITYPAY_CRYPTO": 1,
    "PARITYPAY_FORM": 1,
    "PLATEGA_CARDS": 1,
    "PLATEGA_SBP": 1,
    "PLATEGA_INT": 1,
    "PLATEGA_CRYPTO": 1,
    "YOOKASSA": 1,
    "YOOKASSA_SBP": 1,
    "YOOKASSA_SMART": 1,
    "OVERPAY_CARDS": 10,
    "OVERPAY_SBP": 10,
    "HELEKET": 10,
}


def _native_limits(provider: str) -> tuple[Decimal, Decimal | None]:
    """Учитывает собственные границы касс и действующие настройки автоплатежей."""
    if provider.endswith("_AUTOPAY"):
        from .kassai_autopay_config import KASSAI_AUTOPAY_CONFIG
        from .overpay_autopay_config import OVERPAY_AUTOPAY_CONFIG
        from .payhot_autopay_config import PAYHOT_AUTOPAY_CONFIG
        from .yookassa_autopay_config import YOOKASSA_AUTOPAY_CONFIG

        config = {
            "KASSAI_AUTOPAY": KASSAI_AUTOPAY_CONFIG,
            "OVERPAY_AUTOPAY": OVERPAY_AUTOPAY_CONFIG,
            "PAYHOT_AUTOPAY": PAYHOT_AUTOPAY_CONFIG,
            "YOOKASSA_AUTOPAY": YOOKASSA_AUTOPAY_CONFIG,
        }.get(provider)
        if config is not None:
            return Decimal(str(config["MIN_PAYMENT_AMOUNT"])), Decimal(1_000_000)
    if provider == "KASSA2328":
        from .kassa2328_config import KASSA2328_MAX_AMOUNT_RUB, KASSA2328_MIN_AMOUNT_RUB

        return KASSA2328_MIN_AMOUNT_RUB, KASSA2328_MAX_AMOUNT_RUB
    if provider in {"PAYHOT_CARDS", "PAYHOT_SBP", "PAYHOT_SBERPAY"}:
        from .payhot_config import PAYHOT_MAX_AMOUNT_RUB, PAYHOT_MIN_AMOUNT_RUB

        return PAYHOT_MIN_AMOUNT_RUB, PAYHOT_MAX_AMOUNT_RUB
    return Decimal(0), None


def payment_bounds(provider: str, values: dict | None = None) -> tuple[Decimal, Decimal | None]:
    """Возвращает включительные границы суммы счёта в рублях."""
    row = (PAYMENT_LIMITS if values is None else values).get(provider, {})
    floor, ceiling = _native_limits(provider)
    low = max(floor, Decimal(row.get("min", _DEFAULT_MINIMUM.get(provider, 0))))
    high = Decimal(row["max"]) if "max" in row else ceiling
    return low, min(high, ceiling) if high is not None and ceiling is not None else high


def rubles(value: Decimal) -> str:
    """Оформляет сумму без незначащих нулей."""
    return format(value.normalize(), "f").replace(".", ",") + " ₽"


async def load_payment_limits(session: AsyncSession) -> None:
    """Загружает индивидуальные ограничения касс."""
    values = await session.scalar(select(Setting.value).where(Setting.key == _KEY))
    PAYMENT_LIMITS.clear()
    if isinstance(values, dict):
        PAYMENT_LIMITS.update(values)


async def update_payment_limit(session: AsyncSession, provider: str, field: str, raw: str) -> None:
    """Изменяет одну границу без перезаписи остальных настроек."""
    value = raw.strip().replace(",", ".")
    if field not in ("min", "max") or not re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,2})?", value):
        raise ValueError("Введите сумму в рублях с точностью до копейки или 0 для сброса.")
    amount = Decimal(value)
    floor, ceiling = _native_limits(provider)
    if amount and (amount < floor or (ceiling is not None and amount > ceiling)):
        raise ValueError(
            f"У кассы действует ограничение от {rubles(floor)}" + (f" до {rubles(ceiling)}" if ceiling else "")
        )
    setting = await session.scalar(select(Setting).where(Setting.key == _KEY).with_for_update())
    values = dict(setting.value or {}) if setting else {}
    row = dict(values.get(provider, {}))
    if amount:
        row[field] = str(amount)
    else:
        row.pop(field, None)
    if row:
        values[provider] = row
    else:
        values.pop(provider, None)
    low, high = payment_bounds(provider, values)
    if high is not None and high < low:
        raise ValueError("Минимальный платёж не может быть больше максимального.")
    if setting is None:
        setting = Setting(key=_KEY, description="Границы платежей в рублях по способам оплаты")
        session.add(setting)
    setting.value = values
    await session.commit()
    PAYMENT_LIMITS.clear()
    PAYMENT_LIMITS.update(values)
    settings_cache.update(_KEY, values)
    await publish_runtime_config(_KEY, values)
