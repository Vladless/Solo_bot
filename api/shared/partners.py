from datetime import datetime

from utils.modules_manager import manager


def _partner_settings():
    """Возвращает настройки установленной партнёрской программы."""
    try:
        from modules.partner_program import settings
    except ImportError:
        return None
    return settings


def partner_feature_enabled() -> bool:
    """Проверяет доступность партнёрской программы для новых приглашений."""
    if not manager.is_installed_and_available("partner_program"):
        return False
    settings = _partner_settings()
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
        return float(getattr(_partner_settings(), "PARTNER_BONUS_PERCENTAGES", {}).get(1, 0.0)) * 100.0
    except Exception:
        return 0.0


def row_dt_iso(value) -> str | None:
    """Дата строки в ISO, если это дата."""
    if isinstance(value, datetime):
        return value.isoformat()
    return None
