from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from database.models import Setting
from database.settings_cache import settings_cache

from .runtime_sync import publish_runtime_config, register_runtime_config


TARIFFS_CONFIG: dict[str, Any] = {
    "ALLOW_DOWNGRADE": True,
    "KEY_ADDONS_PACK_MODE": "all",
    "KEY_ADDONS_PRICE_BASE_MODE": "current",
    "KEY_ADDONS_RECALC_PRICE": False,
    "KEY_ADDONS_CARRY_ON_RENEWAL": False,
    "TARIFF_SWITCH_COOLDOWN_DAYS": 0,
    "SUBSCRIPTION_TRANSFER_PRICE": 0,
}
register_runtime_config("TARIFFS_CONFIG", TARIFFS_CONFIG)


async def load_tariffs_config(session: AsyncSession) -> None:
    """Загружает конфиг тарифов из БД."""
    stmt = select(Setting).where(Setting.key == "TARIFFS_CONFIG")
    result = await session.execute(stmt)
    setting = result.scalar_one_or_none()

    if setting is None:
        tariffs_config = TARIFFS_CONFIG.copy()
        setting = Setting(
            key="TARIFFS_CONFIG",
            value=tariffs_config,
            description="Конфигурация тарифов",
        )
        session.add(setting)
    else:
        stored = setting.value or {}
        tariffs_config = TARIFFS_CONFIG.copy()
        tariffs_config.update(stored)
        setting.value = tariffs_config

    TARIFFS_CONFIG.clear()
    TARIFFS_CONFIG.update(tariffs_config)
    await session.flush()


def transfer_price(config: dict) -> int:
    """Проверяет стоимость смены владельца в целых рублях."""
    price = config.get("SUBSCRIPTION_TRANSFER_PRICE", 0)
    if type(price) is not int or not 0 <= price <= 2**53 - 1:
        raise ValueError("Введите стоимость переноса в целых рублях от 0. 0 — бесплатно.")
    return price


async def get_transfer_price(session: AsyncSession, *, lock: bool = False) -> int:
    """Сверяет цену с БД и защищает её от изменения во время списания."""
    query = select(Setting.value).where(Setting.key == "TARIFFS_CONFIG")
    config = await session.scalar(query.with_for_update(read=True) if lock else query)
    return transfer_price(config if config is not None else TARIFFS_CONFIG)


async def update_tariffs_config(session: AsyncSession, new_values: dict[str, Any]) -> None:
    """Обновляет конфиг тарифов."""
    transfer_price(new_values)
    if "TARIFF_SWITCH_COOLDOWN_DAYS" in new_values:
        days = new_values["TARIFF_SWITCH_COOLDOWN_DAYS"]
        if isinstance(days, bool) or not isinstance(days, int) or days < 0:
            raise ValueError("Интервал смены тарифа: целое число дней от 0; 0 — без ограничений.")
    stmt = select(Setting).where(Setting.key == "TARIFFS_CONFIG")
    result = await session.execute(stmt)
    setting = result.scalar_one_or_none()

    if setting is None:
        setting = Setting(
            key="TARIFFS_CONFIG",
            value=new_values,
            description="Конфигурация тарифов",
        )
        session.add(setting)
    else:
        setting.value = new_values

    await session.commit()

    tariffs_config = TARIFFS_CONFIG.copy()
    tariffs_config.update(new_values)

    TARIFFS_CONFIG.clear()
    TARIFFS_CONFIG.update(tariffs_config)
    settings_cache.update("TARIFFS_CONFIG", tariffs_config)
    await publish_runtime_config("TARIFFS_CONFIG", tariffs_config)


def get_override_value(overrides: Any, key: int | str | None) -> Any:
    """Возвращает доплату за вариант по строковому или числовому ключу."""
    if not isinstance(overrides, dict) or key is None:
        return None
    if key in overrides:
        return overrides[key]
    text_key = str(key)
    if text_key in overrides:
        return overrides[text_key]
    try:
        int_key = int(text_key)
    except (TypeError, ValueError):
        return None
    return overrides.get(int_key)


def has_tariff_choices(tariff: dict[str, Any]) -> bool:
    """Пропускает конфигуратор покупки, если настроены только пакеты докупки."""
    return bool(
        tariff.get("configurable")
        and (
            tariff.get("device_options")
            or tariff.get("traffic_options_gb")
            or not tariff.get("traffic_addon_options_gb")
        )
    )


def normalize_tariff_config(tariff: dict[str, Any]) -> dict[str, Any]:
    raw_duration_options = tariff.get("duration_options") or []
    duration_options: list[int] = []
    for value in raw_duration_options:
        try:
            v = int(value)
        except (TypeError, ValueError):
            continue
        if v > 0:
            duration_options.append(v)
    if not duration_options:
        base_duration = int(tariff.get("duration_days") or 0) or 30
        duration_options = [base_duration]
    duration_options = sorted(set(duration_options))

    raw_device_options = tariff.get("device_options") or []
    device_options: list[int] = []
    for value in raw_device_options:
        try:
            v = int(value)
        except (TypeError, ValueError):
            continue
        if v > 0:
            device_options.append(v)
    if not device_options:
        base_device_limit = int(tariff.get("device_limit") or 0)
        if base_device_limit > 0:
            device_options = [base_device_limit]
        else:
            device_options = []
    device_options = sorted(set(device_options))

    raw_traffic_options = tariff.get("traffic_options_gb")
    traffic_options_gb: list[int] | None
    if raw_traffic_options is None:
        traffic_options_gb = None
    else:
        traffic_values: list[int] = []
        has_unlimited = False
        for value in raw_traffic_options:
            try:
                v = int(value)
            except (TypeError, ValueError):
                continue
            if v == 0:
                has_unlimited = True
            elif v > 0:
                traffic_values.append(v)
        if not traffic_values and not has_unlimited:
            traffic_options_gb = None
        else:
            unique_values = sorted(set(traffic_values))
            if has_unlimited:
                traffic_options_gb = [0] + unique_values
            else:
                traffic_options_gb = unique_values

    return {
        "duration_options": duration_options,
        "device_options": device_options,
        "traffic_options_gb": traffic_options_gb,
    }
