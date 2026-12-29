import os
import re

from urllib.parse import urlsplit

from settings import config


def _text(name: str, default: str = "") -> str:
    """Читает параметр PayRed из окружения или настроек бота."""
    value = os.environ.get(name, getattr(config, name, default))
    return str(value or "").strip()


PAYRED_PROJECT_ID = _text("PAYRED_PROJECT_ID")
PAYRED_ENVIRONMENT = _text("PAYRED_ENVIRONMENT", "live").lower()
PAYRED_KEY = _text("PAYRED_KEY")
PAYRED_WEBHOOK_SECRET = _text("PAYRED_WEBHOOK_SECRET")
PAYRED_WEBHOOK_URL = _text("PAYRED_WEBHOOK_URL")
if PAYRED_WEBHOOK_SECRET and not PAYRED_WEBHOOK_URL:
    PAYRED_WEBHOOK_URL = _text("WEBHOOK_HOST").rstrip("/") + "/payred/webhook"


def credentials_ready() -> bool:
    """Проверяет проект и соответствие ключа выбранной среде."""
    prefix = f"pr_{PAYRED_ENVIRONMENT}_"
    return (
        PAYRED_ENVIRONMENT in {"live", "test"}
        and bool(re.fullmatch(r"[1-9][0-9]*", PAYRED_PROJECT_ID))
        and PAYRED_KEY.startswith(prefix)
        and len(PAYRED_KEY) > len(prefix)
        and PAYRED_KEY.isascii()
        and PAYRED_KEY.isprintable()
        and " " not in PAYRED_KEY
    )


def configured() -> bool:
    """Проверяет реквизиты проекта и адрес доставки уведомлений."""
    if not credentials_ready():
        return False
    if not PAYRED_WEBHOOK_SECRET and not PAYRED_WEBHOOK_URL:
        return True
    try:
        url = urlsplit(PAYRED_WEBHOOK_URL)
        return (
            PAYRED_WEBHOOK_SECRET.startswith("whsec_")
            and len(PAYRED_WEBHOOK_SECRET) > len("whsec_")
            and url.scheme == "https"
            and bool(url.hostname)
            and url.port in (None, 443)
            and url.username is None
            and not url.fragment
        )
    except ValueError:
        return False
