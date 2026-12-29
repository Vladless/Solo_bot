from datetime import datetime
from importlib import import_module
from types import ModuleType

from fastapi.responses import ORJSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from database import partners as pdb
from utils.modules_manager import manager


def partner_payout_helpers() -> ModuleType | None:
    """Загружает обработчики реквизитов только для доступного модуля."""
    if not manager.is_installed_and_available("partner_program"):
        return None
    try:
        return import_module(f"{manager.pkg('partner_program')}.handlers.utils")
    except ImportError:
        return None


def partner_settings() -> ModuleType | None:
    """Возвращает настройки установленной партнёрской программы."""
    try:
        return import_module(f"{manager.pkg('partner_program')}.settings")
    except ImportError:
        return None


def partner_payout_config() -> tuple[ModuleType, ModuleType] | None:
    """Читает кнопки и настройки доступных способов вывода."""
    try:
        buttons = import_module(f"{manager.pkg('partner_program')}.buttons")
        settings = partner_settings()
    except Exception:
        return None
    return (buttons, settings) if settings is not None else None


def _disabled_payout_methods() -> list[str]:
    """Возвращает отключённые способы только при наличии всех настроек."""
    config = partner_payout_config()
    if config is None:
        return []
    buttons, settings = config
    try:
        states = {
            "CARD": settings.ENABLE_PAYOUT_CARD,
            "USDT": settings.ENABLE_PAYOUT_USDT,
            "TON": settings.ENABLE_PAYOUT_TON,
            "SBP": settings.ENABLE_PAYOUT_SBP,
        }
    except AttributeError:
        return []
    return [getattr(buttons, f"METHOD_{key}") for key, enabled in states.items() if not enabled]


async def reset_disabled_methods(session: AsyncSession) -> ORJSONResponse:
    """Сбрасывает реквизиты для отключённых способов вывода."""
    disabled = _disabled_payout_methods()
    if not disabled:
        return ORJSONResponse(content={"success": True, "message": "Отключённых методов нет"}, status_code=200)
    await pdb.reset_payout_methods(session, disabled)
    return ORJSONResponse(content={"success": True, "message": "Отключённые методы сброшены"}, status_code=200)


def partner_feature_enabled() -> bool:
    """Проверяет доступность партнёрской программы для новых приглашений."""
    if not manager.is_installed_and_available("partner_program"):
        return False
    settings = partner_settings()
    if settings is None:
        return False
    for key in ("PARTNER_PROGRAM_ENABLED", "PARTNER_BUTTON_ENABLED", "PARTNER_ENABLED"):
        value = getattr(settings, key, None)
        if isinstance(value, bool):
            return value
    return True


def parse_percent(value: float) -> float | None:
    """Приводит партнёрский процент к шкале 0–100."""
    try:
        val = float(value)
    except (TypeError, ValueError):
        return None
    if 0.0 <= val <= 1.0:
        val *= 100.0
    if 0.0 <= val <= 100.0:
        return val
    return None


def default_partner_percent() -> float:
    """Процент первого уровня из настроек партнёрской программы."""
    try:
        return float(getattr(partner_settings(), "PARTNER_BONUS_PERCENTAGES", {}).get(1, 0.0)) * 100.0
    except Exception:
        return 0.0


def row_dt_iso(value) -> str | None:
    """Дата строки в ISO, если это дата."""
    if isinstance(value, datetime):
        return value.isoformat()
    return None
