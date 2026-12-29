import re

from collections.abc import Mapping
from urllib.parse import unquote, urlsplit


def valid_subscription_page_url(value: object) -> str | None:
    """Проверяет адрес страницы, сохраняя параметры ссылки."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or "\\" in value or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value):
        return None
    try:
        url = urlsplit(value)
        if url.scheme in {"http", "https"} and url.hostname and url.username is None and url.password is None:
            if url.port == 0:
                return None
            return value
    except ValueError:
        pass
    return None


def _numeric_tail(value: object) -> int | None:
    if not isinstance(value, str | int) or isinstance(value, bool):
        return None
    text = str(value)
    if not re.fullmatch(r"-?[0-9]+", text):
        return None
    try:
        return int(text)
    except ValueError:
        return None


def panel_subscription_short_uuid(link: str | None, username: str | None) -> str | None:
    """Извлекает shortUuid из прямой ссылки Remnawave."""
    if not isinstance(link, str):
        return None
    try:
        parsed = urlsplit(link.strip())
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or not parsed.netloc or parsed.query or parsed.fragment:
        return None
    parts = parsed.path.rstrip("/").rsplit("/", 2)
    token = parts[-1]
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", token):
        return None
    if len(parts) >= 2 and unquote(parts[-2]) == username and _numeric_tail(token) is not None:
        return None
    return token


def key_panel_subscription_url(key, email: str | None = None) -> str | None:
    """Извлекает ссылку панели из записи БД или кэша."""
    if isinstance(key, Mapping):
        links = (key.get("remnawave_link"), key.get("key"))
        username = email or key.get("email")
    else:
        links = (getattr(key, "remnawave_link", None), getattr(key, "key", None))
        username = email or getattr(key, "email", None)
    for link in links:
        if panel_subscription_short_uuid(link, username):
            return link.strip()
    return None


def saved_public_subscription_tail(link: str | None, email: str, public_link: str) -> int | None:
    """Извлекает числовой хвост доверенной ссылки подписки."""
    if not isinstance(link, str) or not email or any(char in email for char in "/?#"):
        return None
    try:
        base, saved = urlsplit(public_link), urlsplit(link)
    except (TypeError, ValueError):
        return None
    if base.scheme not in ("http", "https") or not base.netloc or base.query or base.fragment:
        return None
    if (saved.scheme, saved.netloc) != (base.scheme, base.netloc) or saved.query or saved.fragment:
        return None
    prefix = f"{base.path.rstrip('/')}/{email}/"
    if not saved.path.startswith(prefix):
        return None
    return _numeric_tail(saved.path[len(prefix) :])


def subscription_tail_matches(
    requested_tail: object,
    current_tg: int | None,
    saved_link: str | None,
    email: str,
    public_link: str,
) -> bool:
    """Проверяет хвост ссылки по текущему Telegram ID или сохранённой ссылке."""
    requested = _numeric_tail(requested_tail)
    if requested is None:
        return False
    current = _numeric_tail(current_tg)
    saved = saved_public_subscription_tail(saved_link, email, public_link)
    return (current is not None and requested == current) or (saved is not None and requested == saved)


def preserve_saved_public_link(
    candidate: str | None,
    saved_link: str | None,
    email: str,
    public_link: str,
) -> str | None:
    """Сохраняет ранее выданную публичную ссылку ключа."""
    if (
        saved_public_subscription_tail(candidate, email, public_link) is not None
        and saved_public_subscription_tail(saved_link, email, public_link) is not None
    ):
        return saved_link
    return candidate
