from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from math import isfinite
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from database.models import Setting
from database.settings_cache import settings_cache

from ..defaults import CASHBACK_WINDOW_FIELDS, DEFAULT_MONEY_CONFIG
from .runtime_sync import publish_runtime_config, register_runtime_config


MONEY_CONFIG: dict[str, Any] = DEFAULT_MONEY_CONFIG.copy()
register_runtime_config("MONEY_CONFIG", MONEY_CONFIG)


CASHBACK_RATE_FIELDS = {
    "balance_topup": "CASHBACK",
    "tariff_purchase": "CASHBACK_TARIFF_PERCENT",
    "key_renewal": "CASHBACK_RENEWAL_PERCENT",
    "gift_create": "CASHBACK_GIFT_PERCENT",
    "key_addons": "CASHBACK_ADDONS_PERCENT",
}


_MOSCOW = ZoneInfo("Europe/Moscow")
_payment_cashback_policy: ContextVar[tuple[dict[str, Any], datetime] | None] = ContextVar(
    "payment_cashback", default=None
)


@asynccontextmanager
async def payment_cashback_policy() -> AsyncIterator[None]:
    """Фиксирует ставки и время расчёта при обработке одного платежа."""
    if _payment_cashback_policy.get() is not None:
        yield
        return
    token = _payment_cashback_policy.set((MONEY_CONFIG.copy(), datetime.now(UTC)))
    try:
        yield
    finally:
        _payment_cashback_policy.reset(token)


def _configured_rate(operation: str, config: dict[str, Any]) -> float:
    key = CASHBACK_RATE_FIELDS.get(operation)
    if key is None:
        return 0.0
    try:
        rate = float(config.get(key, DEFAULT_MONEY_CONFIG[key]) or 0)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    if not isfinite(rate) or rate <= 0 or (operation != "balance_topup" and rate > 100):
        return 0.0
    return rate


def _window_time(value: str | None) -> datetime | None:
    """Разбирает границу акции и приводит время к UTC."""
    if value is None or value == "":
        return None
    if not isinstance(value, str) or len(value) > 64:
        raise ValueError("Введите дату и время, например 31.12.2026 23:00 (МСК)")
    raw = value.strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        try:
            dt = datetime.strptime(raw, "%d.%m.%Y %H:%M")
        except ValueError as exc:
            raise ValueError("Введите дату и время, например 31.12.2026 23:00 (МСК)") from exc
    try:
        return (dt if dt.tzinfo is not None else dt.replace(tzinfo=_MOSCOW)).astimezone(UTC)
    except OverflowError as exc:
        raise ValueError("Дата акции выходит за допустимые границы") from exc


@dataclass(frozen=True, slots=True)
class CashbackQuote:
    mode: str
    rate: float
    reward_rub: int
    configured_rate: float
    starts_at: datetime | None
    ends_at: datetime | None
    status: str
    new_recipient_only: bool = False


def cashback_quote(
    operation: str, amount: float, *, config: dict[str, Any] | None = None, at: datetime | None = None
) -> CashbackQuote:
    """Рассчитывает кэшбэк по ставке и расписанию на момент операции."""
    policy = _payment_cashback_policy.get()
    if config is None:
        config = policy[0] if policy else MONEY_CONFIG
    now = at or (policy[1] if policy else datetime.now(UTC))
    if now.tzinfo is None:
        now = now.replace(tzinfo=_MOSCOW)
    mode = config.get("CASHBACK_MODE", "payments")
    configured = _configured_rate(operation, config)
    pair = CASHBACK_WINDOW_FIELDS.get(operation)
    starts_at = ends_at = None
    status = "disabled"
    if pair:
        try:
            starts_at = _window_time(config.get(pair[0]))
            ends_at = _window_time(config.get(pair[1]))
        except (ValueError, OverflowError):
            pass
        else:
            if not configured or mode != ("payments" if operation == "balance_topup" else "purchases"):
                status = "disabled"
            elif starts_at and ends_at and ends_at <= starts_at:
                status = "disabled"
            elif starts_at and now < starts_at:
                status = "upcoming"
            elif ends_at and now >= ends_at:
                status = "expired"
            else:
                status = "active"
    rate = configured if status == "active" else 0.0
    reward = round(amount * (rate / 100)) if rate and amount > 0 else 0
    new_recipient_only = operation == "gift_create" and config.get("CASHBACK_GIFT_NEW_ONLY") is True
    return CashbackQuote(mode, rate, reward, configured, starts_at, ends_at, status, new_recipient_only)


def cashback_rate(operation: str, *, config: dict[str, Any] | None = None, at: datetime | None = None) -> float:
    """Возвращает действующий процент для операции."""
    return cashback_quote(operation, 0, config=config, at=at).rate


def validate_cashback_settings(values: dict[str, Any]) -> dict[str, Any]:
    """Проверяет режим и проценты кэшбэка перед сохранением."""
    clean = values.copy()
    if "CASHBACK_MODE" in clean and clean["CASHBACK_MODE"] not in ("payments", "purchases"):
        raise ValueError("Неизвестный режим кэшбэка")
    for key in ("CASHBACK_GIFT_NEW_ONLY", "REFERRAL_REWARD_NEW_ONLY"):
        if key in clean and not isinstance(clean[key], bool):
            raise ValueError("Выберите аудиторию вознаграждения переключателем")
    for key in CASHBACK_RATE_FIELDS.values():
        if key not in clean:
            continue
        raw = clean[key]
        if key == "CASHBACK" and raw is False:
            raw = 0
        if isinstance(raw, bool) or not isinstance(raw, float | int | str):
            raise ValueError("Введите процент кэшбэка от 0 до 100")
        try:
            rate = float(raw)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("Введите процент кэшбэка от 0 до 100") from exc
        if not 0 <= rate <= 100:
            raise ValueError("Введите процент кэшбэка от 0 до 100")
        clean[key] = rate
    return clean


def _update_cashback_windows(merged: dict, changes: dict) -> None:
    """Проверяет изменённые границы с учётом сохранённой пары."""
    for start_key, end_key in CASHBACK_WINDOW_FIELDS.values():
        if start_key not in changes and end_key not in changes:
            continue
        start = _window_time(merged.get(start_key))
        end = _window_time(merged.get(end_key))
        if start and end and end <= start:
            raise ValueError("Окончание акции должно быть позже её начала")
        merged[start_key] = start.isoformat() if start else ""
        merged[end_key] = end.isoformat() if end else ""


def get_currency_mode() -> tuple[str, bool]:
    mode_cfg = MONEY_CONFIG.get("CURRENCY_MODE", "RUB")
    raw = str(mode_cfg or "RUB").upper()

    if raw not in ("RUB", "USD", "RUB+USD", "RUB+USD_ONE_SCREEN"):
        raw = "RUB"

    one_screen = raw == "RUB+USD_ONE_SCREEN"
    if raw in ("RUB+USD", "RUB+USD_ONE_SCREEN"):
        base_mode = "RUB+USD"
    else:
        base_mode = raw

    return base_mode, one_screen


async def load_money_config(session: AsyncSession) -> None:
    stmt = select(Setting).where(Setting.key == "MONEY_CONFIG")
    result = await session.execute(stmt)
    setting = result.scalar_one_or_none()

    money_config = {**DEFAULT_MONEY_CONFIG, **((setting.value or {}) if setting is not None else {})}
    for pair in CASHBACK_WINDOW_FIELDS.values():
        for key in pair:
            try:
                value = _window_time(money_config[key])
            except ValueError:
                continue
            money_config[key] = value.isoformat() if value else ""
    if setting is None:
        setting = Setting(
            key="MONEY_CONFIG",
            value=money_config,
            description="Конфигурация валютных настроек",
        )
        session.add(setting)
    else:
        setting.value = money_config

    MONEY_CONFIG.clear()
    MONEY_CONFIG.update(money_config)
    await session.flush()


async def update_money_config(session: AsyncSession, new_values: dict[str, Any]) -> None:
    new_values = validate_cashback_settings(new_values)
    stmt = (
        select(Setting).where(Setting.key == "MONEY_CONFIG").with_for_update().execution_options(populate_existing=True)
    )
    result = await session.execute(stmt)
    setting = result.scalar_one_or_none()
    stored = setting.value if setting is not None else {}
    money_config = {**DEFAULT_MONEY_CONFIG, **(stored or {}), **new_values}
    _update_cashback_windows(money_config, new_values)

    if setting is None:
        setting = Setting(
            key="MONEY_CONFIG",
            value=money_config,
            description="Конфигурация валютных настроек",
        )
        session.add(setting)
    else:
        setting.value = money_config

    await session.commit()

    MONEY_CONFIG.clear()
    MONEY_CONFIG.update(money_config)
    settings_cache.update("MONEY_CONFIG", money_config)
    await publish_runtime_config("MONEY_CONFIG", money_config)
