from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from database.models import Setting
from database.settings_cache import settings_cache

from ..defaults import DEFAULT_NOTIFICATIONS_CONFIG
from .runtime_sync import publish_runtime_config, register_runtime_config
from .traffic_notifications import validate_traffic_notification_settings


NOTIFICATIONS_CONFIG: dict[str, Any] = DEFAULT_NOTIFICATIONS_CONFIG.copy()
register_runtime_config("NOTIFICATIONS_CONFIG", NOTIFICATIONS_CONFIG)


ADMIN_ROUTE_LIMITS = {
    "ADMIN_GROUP_ID": (-(2**52 - 1), 0),
    "ADMIN_NEW_USER_TOPIC_ID": (0, 2**31 - 1),
    "ADMIN_PAYMENT_TOPIC_ID": (0, 2**31 - 1),
}


class NotificationRouteError(ValueError):
    """Ошибка адреса доставки уведомлений."""


def validate_admin_route(config: dict) -> None:
    """Проверяет ID группы и тем Telegram."""
    for key, (low, high) in ADMIN_ROUTE_LIMITS.items():
        value = config.get(key, 0)
        if type(value) is not int or not low <= value <= high:
            if key == "ADMIN_GROUP_ID":
                raise NotificationRouteError(
                    "ID группы должен быть отрицательным целым числом. Для отключения введите 0."
                )
            raise NotificationRouteError("Укажите положительный ID темы или 0 для общей темы.")
    if not isinstance(config.get("ADMIN_GROUP_COPY_ENABLED", False), bool):
        raise NotificationRouteError("Некорректная настройка копий уведомлений.")


async def load_notifications_config(session: AsyncSession) -> None:
    stmt = select(Setting).where(Setting.key == "NOTIFICATIONS_CONFIG")
    result = await session.execute(stmt)
    setting = result.scalar_one_or_none()

    if setting is None:
        notifications_config = DEFAULT_NOTIFICATIONS_CONFIG.copy()
        setting = Setting(
            key="NOTIFICATIONS_CONFIG",
            value=notifications_config,
            description="Конфигурация уведомлений",
        )
        session.add(setting)
    else:
        stored = setting.value or {}
        notifications_config = DEFAULT_NOTIFICATIONS_CONFIG.copy()
        notifications_config.update(stored)
        setting.value = notifications_config

    NOTIFICATIONS_CONFIG.clear()
    NOTIFICATIONS_CONFIG.update(notifications_config)
    await session.flush()


async def update_notifications_config(session: AsyncSession, new_values: dict[str, Any]) -> None:
    notifications_config = {**DEFAULT_NOTIFICATIONS_CONFIG, **NOTIFICATIONS_CONFIG, **new_values}
    validate_admin_route(notifications_config)
    validate_traffic_notification_settings(notifications_config)
    stmt = select(Setting).where(Setting.key == "NOTIFICATIONS_CONFIG")
    result = await session.execute(stmt)
    setting = result.scalar_one_or_none()

    if setting is None:
        setting = Setting(
            key="NOTIFICATIONS_CONFIG",
            value=notifications_config,
            description="Конфигурация уведомлений",
        )
        session.add(setting)
    else:
        setting.value = notifications_config

    await session.commit()

    NOTIFICATIONS_CONFIG.clear()
    NOTIFICATIONS_CONFIG.update(notifications_config)
    settings_cache.update("NOTIFICATIONS_CONFIG", notifications_config)
    await publish_runtime_config("NOTIFICATIONS_CONFIG", notifications_config)
