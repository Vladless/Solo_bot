from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from math import isfinite
from typing import Any, Literal, TypeGuard, get_args
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from database.models import Setting
from database.models.gifts import GiftCashbackRule
from database.settings_cache import settings_cache
from settings.config import REFERRAL_BONUS_PERCENTAGES

from ..defaults import CASHBACK_WINDOW_FIELDS, DEFAULT_MONEY_CONFIG
from ..referral_rates import parse_referral_rates
from .runtime_sync import publish_runtime_config, register_runtime_config


MONEY_CONFIG: dict[str, Any] = DEFAULT_MONEY_CONFIG.copy()
register_runtime_config("MONEY_CONFIG", MONEY_CONFIG)


ReferralNewClientSource = Literal["link_or_gift", "link", "gift"]
_REFERRAL_RATE_FIELDS = ("REFERRAL_LINK_REWARD_RATES", "REFERRAL_GIFT_REWARD_RATES")


def referral_stats_depth(values: dict[str, Any] | None = None) -> int:
    """Возвращает предельный уровень статистики по всем источникам."""
    config = MONEY_CONFIG if values is None else values
    levels = set(REFERRAL_BONUS_PERCENTAGES)
    for key in _REFERRAL_RATE_FIELDS:
        levels.update(parse_referral_rates(config.get(key, "")))
    return max(levels, default=1)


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


def _is_referral_new_client_source(value: object) -> TypeGuard[ReferralNewClientSource]:
    return isinstance(value, str) and value in get_args(ReferralNewClientSource)


def get_referral_new_client_source() -> ReferralNewClientSource:
    """Возвращает источник первой регистрации для реферальных выплат."""
    source = MONEY_CONFIG.get("REFERRAL_NEW_CLIENT_SOURCE")
    return source if _is_referral_new_client_source(source) else "link_or_gift"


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
    gift_rule: GiftCashbackRule = "purchase"

    @property
    def new_recipient_only(self) -> bool:
        return self.gift_rule == "new_activation"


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
    gift_rule = config.get("CASHBACK_GIFT_RULE", "purchase") if operation == "gift_create" else "purchase"
    return CashbackQuote(mode, rate, reward, configured, starts_at, ends_at, status, gift_rule)


def cashback_rate(operation: str, *, config: dict[str, Any] | None = None, at: datetime | None = None) -> float:
    """Возвращает действующий процент для операции."""
    return cashback_quote(operation, 0, config=config, at=at).rate


def validate_cashback_settings(values: dict[str, Any]) -> dict[str, Any]:
    """Проверяет условия кэшбэка и реферальных выплат перед сохранением."""
    clean = values.copy()
    if "CASHBACK_MODE" in clean and clean["CASHBACK_MODE"] not in ("payments", "purchases"):
        raise ValueError("Неизвестный режим кэшбэка")
    if "CASHBACK_GIFT_NEW_ONLY" in clean:
        raise ValueError("Выберите условие начисления кэшбэка за подарок")
    if "CASHBACK_GIFT_RULE" in clean and clean["CASHBACK_GIFT_RULE"] not in get_args(GiftCashbackRule):
        raise ValueError("Выберите одно из трёх условий начисления кэшбэка за подарок")
    if "REFERRAL_REWARD_NEW_ONLY" in clean and not isinstance(clean["REFERRAL_REWARD_NEW_ONLY"], bool):
        raise ValueError("Выберите аудиторию вознаграждения переключателем")
    if "REFERRAL_NEW_CLIENT_SOURCE" in clean and not _is_referral_new_client_source(
        clean["REFERRAL_NEW_CLIENT_SOURCE"]
    ):
        raise ValueError("Выберите источник первой регистрации реферала")
    for key in _REFERRAL_RATE_FIELDS:
        if key in clean:
            parse_referral_rates(clean[key])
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


def normalize_money_config(stored: dict[str, Any]) -> dict[str, Any]:
    """Приводит сохранённые правила кэшбэка и реферальных выплат к текущему формату."""
    values = stored.copy()
    if "CASHBACK_GIFT_NEW_ONLY" in values:
        new_only = values.pop("CASHBACK_GIFT_NEW_ONLY")
        values.setdefault("CASHBACK_GIFT_RULE", "new_activation" if new_only is True else "purchase")
    if not _is_referral_new_client_source(values.get("REFERRAL_NEW_CLIENT_SOURCE")):
        values.pop("REFERRAL_NEW_CLIENT_SOURCE", None)
    for key in _REFERRAL_RATE_FIELDS:
        if key in values:
            try:
                parse_referral_rates(values[key])
            except ValueError:
                del values[key]
    return {**DEFAULT_MONEY_CONFIG, **values}


async def load_money_config(session: AsyncSession) -> None:
    stmt = (
        select(Setting).where(Setting.key == "MONEY_CONFIG").with_for_update().execution_options(populate_existing=True)
    )
    result = await session.execute(stmt)
    setting = result.scalar_one_or_none()

    money_config = normalize_money_config((setting.value if setting else None) or {})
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


async def update_money_config(
    session: AsyncSession,
    new_values: dict[str, Any],
    *,
    replace: bool = False,
    description: str | None = None,
) -> Setting:
    new_values = validate_cashback_settings(new_values)
    stmt = (
        select(Setting).where(Setting.key == "MONEY_CONFIG").with_for_update().execution_options(populate_existing=True)
    )
    result = await session.execute(stmt)
    setting = result.scalar_one_or_none()
    previous = normalize_money_config((setting.value if setting is not None else None) or {})
    money_config = {**(DEFAULT_MONEY_CONFIG if replace else previous), **new_values}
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
    if description is not None:
        setting.description = description

    await session.commit()

    MONEY_CONFIG.clear()
    MONEY_CONFIG.update(money_config)
    settings_cache.update(
        "MONEY_CONFIG", money_config, setting.description, created_at=setting.created_at, updated_at=setting.updated_at
    )
    await publish_runtime_config("MONEY_CONFIG", money_config)
    if referral_stats_depth(previous) != referral_stats_depth(money_config):
        from core.redis_cache import cache_delete_pattern

        await cache_delete_pattern("referral_stats:*")
    return setting
