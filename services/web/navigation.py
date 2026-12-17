import re

from base64 import urlsafe_b64encode
from urllib.parse import urlencode, urlsplit


_RESERVED_KEYS = {
    "tab",
    "tabGroup",
    "cabinetTab",
    "screen",
    "cabinetScreen",
    "variant",
    "intent",
    "sp",
    "packScreen",
    "packPresentation",
}
_OBJECT_KEYS = {
    "__proto__",
    "constructor",
    "toString",
    "toLocaleString",
    "valueOf",
    "hasOwnProperty",
    "isPrototypeOf",
    "propertyIsEnumerable",
    "__defineGetter__",
    "__defineSetter__",
    "__lookupGetter__",
    "__lookupSetter__",
}


def is_navigation_intent(value: object) -> bool:
    """Проверяет имя назначения, в том числе локальное имя набора."""
    return isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9._:-]{0,95}", value) is not None


def is_screen_identifier(value: object) -> bool:
    """Проверяет локальный идентификатор экрана или его владельца."""
    return isinstance(value, str) and bool(re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", value)) and value not in _OBJECT_KEYS


def navigation_params(params: dict[str, str] | None) -> dict[str, str]:
    """Отделяет параметры экрана от служебных полей адреса и Telegram."""
    return {
        name: value
        for name, value in (params or {}).items()
        if is_screen_identifier(name)
        and name not in _RESERVED_KEYS
        and not name.lower().startswith("tgwebapp")
        and isinstance(value, str)
        and value
    }


def navigation_href(intent: str, params: dict[str, str] | None = None) -> str:
    """Строит локальную ссылку для уведомления с выбором экрана при открытии."""
    if not is_navigation_intent(intent):
        raise ValueError("Некорректное назначение")
    return "/dashboard?" + urlencode({"intent": intent, **navigation_params(params)})


def navigation_url(intent: str, params: dict[str, str] | None = None) -> str | None:
    """Готовит ссылку для кнопки бота по настройкам открытия кабинета."""
    from core.settings.web_config import (
        get_site_url,
        is_web_enabled,
        is_web_open_in_browser,
        telegram_web_app_return_base,
    )

    if not is_web_enabled() or not is_navigation_intent(intent):
        return None
    href = navigation_href(intent, params)
    if is_web_open_in_browser():
        base = get_site_url()
        try:
            parts = urlsplit(base)
            if parts.scheme not in {"https", "http"} or not parts.hostname or parts.query or parts.fragment:
                return None
            if parts.username is not None or parts.port == 0 or re.search(r"[\s\\]", base):
                return None
        except ValueError:
            return None
        return base + href

    base = re.split("[?#]", telegram_web_app_return_base() or "", maxsplit=1)[0].rstrip("/")
    if not re.fullmatch(r"https://(?:t|telegram)\.me/[a-z0-9_]+(?:/[a-z0-9_]+)?", base, re.I):
        return None
    ticket = (params or {}).get("ticket")
    if (
        intent == "support"
        and params == {"ticket": ticket}
        and isinstance(ticket, str)
        and re.fullmatch(r"[a-zA-Z0-9_-]{1,36}", ticket)
    ):
        start = "ticket_" + ticket
    else:
        query = href.partition("?")[2]
        start = "nav_" + urlsafe_b64encode(query.encode()).decode().rstrip("=")
    if len(start) > 512:
        return None
    return f"{base}?startapp={start}"
