from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from database.models import Setting
from database.settings import get_setting
from database.settings_cache import settings_cache

from ..defaults import DEFAULT_WEB_CONFIG
from .runtime_sync import publish_runtime_config, register_runtime_config


WEB_CONFIG: dict[str, Any] = DEFAULT_WEB_CONFIG.copy()
WEB_SETTING_KEY = "WEB_CONFIG"
register_runtime_config(WEB_SETTING_KEY, WEB_CONFIG)


async def refresh_web_config(session: AsyncSession) -> dict[str, Any]:
    """Читает актуальные настройки сайта без записи в БД."""
    stored = await get_setting(session, WEB_SETTING_KEY, {})
    if not isinstance(stored, dict):
        raise ValueError("Настройки сайта должны быть объектом")
    web_config = {**DEFAULT_WEB_CONFIG, **stored}
    WEB_CONFIG.clear()
    WEB_CONFIG.update(web_config)
    return dict(web_config)


async def load_web_config(session: AsyncSession) -> None:
    stmt = select(Setting).where(Setting.key == WEB_SETTING_KEY)
    result = await session.execute(stmt)
    setting = result.scalar_one_or_none()

    if setting is None:
        web_config = DEFAULT_WEB_CONFIG.copy()
        setting = Setting(
            key=WEB_SETTING_KEY,
            value=web_config,
            description="Конфигурация веб-сайта",
        )
        session.add(setting)
    else:
        stored = setting.value or {}
        web_config = DEFAULT_WEB_CONFIG.copy()
        web_config.update(stored)
        setting.value = web_config

    WEB_CONFIG.clear()
    WEB_CONFIG.update(web_config)
    await session.flush()


async def update_web_config(session: AsyncSession, new_values: dict[str, Any]) -> None:
    if not isinstance(new_values, dict):
        raise ValueError("Настройки сайта должны быть объектом")
    stmt = (
        select(Setting)
        .where(Setting.key == WEB_SETTING_KEY)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    result = await session.execute(stmt)
    setting = result.scalar_one_or_none()
    web_config = DEFAULT_WEB_CONFIG.copy()
    if setting is not None and isinstance(setting.value, dict):
        web_config.update(setting.value)
    web_config.update(new_values)

    if setting is None:
        setting = Setting(
            key=WEB_SETTING_KEY,
            value=web_config,
            description="Конфигурация веб-сайта",
        )
        session.add(setting)
    else:
        setting.value = web_config

    await session.commit()

    WEB_CONFIG.clear()
    WEB_CONFIG.update(web_config)
    settings_cache.update(WEB_SETTING_KEY, web_config)
    await publish_runtime_config(WEB_SETTING_KEY, web_config)


def get_site_url() -> str:
    """Возвращает SITE_URL из WEB_CONFIG, или из config.py как fallback."""
    url = str(WEB_CONFIG.get("SITE_URL") or "").strip()
    if url:
        return url.rstrip("/")
    from settings.config import SITE_URL

    return SITE_URL.rstrip("/") if SITE_URL else ""


def telegram_web_app_return_base() -> str | None:
    """Адрес основного или отдельного Mini App для переходов из Telegram."""
    from settings.config import TELEGRAM_WEBAPP_DIRECT_LINK, TELEGRAM_WEBAPP_SHORT_NAME, USERNAME_BOT

    direct = str(TELEGRAM_WEBAPP_DIRECT_LINK or "").strip().rstrip("/")
    if direct:
        if direct.lower().startswith("http://"):
            direct = "https://" + direct[7:]
        if direct.lower().startswith(("https://t.me/", "https://telegram.me/")):
            return direct
    bot = USERNAME_BOT.replace("@", "").strip()
    sn = str(TELEGRAM_WEBAPP_SHORT_NAME or "").strip()
    if bot and sn:
        return f"https://telegram.me/{bot}/{sn}"
    if bot:
        return f"https://telegram.me/{bot}"
    return None


def is_web_enabled() -> bool:
    return bool(WEB_CONFIG.get("WEB_ENABLED", False))


def is_email_binding_enabled() -> bool:
    return bool(WEB_CONFIG.get("EMAIL_BINDING_ENABLED", False))


def is_email_binding_verification_enabled() -> bool:
    """Проверяет включение подтверждения почты кодом."""
    return bool(WEB_CONFIG.get("EMAIL_BINDING_VERIFY_ENABLED", False))


def is_email_binding_reminder_enabled() -> bool:
    """Проверяет включение напоминания о привязке почты."""
    return WEB_CONFIG.get("EMAIL_BINDING_REMINDER_ENABLED") is True


def get_email_binding_reminder_interval_days() -> int:
    """Возвращает интервал напоминания о почте в днях."""
    value = WEB_CONFIG.get("EMAIL_BINDING_REMINDER_INTERVAL_DAYS", 7)
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 365:
        return 7
    return value


def get_site_mode() -> str:
    """Режим сайта: full — с лендингом, cabinet_only — только кабинет, webapp_only — только веб-апп."""
    return str(WEB_CONFIG.get("SITE_MODE", "full")).strip() or "full"


def is_cabinet_only() -> bool:
    """Сайт работает только как кабинет: витрина скрыта."""
    return get_site_mode() == "cabinet_only"


def is_webapp_only() -> bool:
    """Сайт живёт только внутри Telegram: браузерная витрина и вход по почте не нужны."""
    return get_site_mode() == "webapp_only"


def is_web_open_in_browser() -> bool:
    if is_webapp_only():
        return False
    return bool(WEB_CONFIG.get("WEB_OPEN_IN_BROWSER", False))


def get_web_node_status_interval_min() -> int:
    try:
        return max(1, int(WEB_CONFIG.get("WEB_NODE_STATUS_INTERVAL_MIN") or 1))
    except (TypeError, ValueError):
        return 1
