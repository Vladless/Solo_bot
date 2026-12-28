import html

from datetime import UTC, datetime
from zoneinfo import ZoneInfo


_MOSCOW = ZoneInfo("Europe/Moscow")


def format_device_date(raw: object, *, show_zone: bool = False) -> str:
    """Показывает время устройства по Москве, считая даты без смещения временем UTC."""
    value = str(raw or "").strip()
    if not value:
        return "—"
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        local = parsed.astimezone(_MOSCOW)
    except (ValueError, OverflowError):
        return html.escape(value[:19])
    return local.strftime("%d.%m.%Y %H:%M МСК" if show_zone else "%d.%m.%Y %H:%M")
