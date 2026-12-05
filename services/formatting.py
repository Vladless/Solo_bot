from __future__ import annotations

from math import isfinite

from core.referral_rates import ReferralRate, effective_referral_rates
from settings import texts
from settings.config import USERNAME_BOT


def cashback_history_purpose(metadata: dict | None) -> str:
    """Описывает начисление по ставке и сумме, записанным при оплате."""
    meta = metadata if isinstance(metadata, dict) else {}
    operation = meta.get("operation")
    name = texts.CASHBACK_HISTORY_OPERATIONS.get(operation) if isinstance(operation, str) else None
    if not name:
        return texts.CASHBACK_HISTORY_LABEL
    gift_rule = meta.get("gift_rule", "new_activation" if meta.get("new_recipient_only") else "purchase")
    if operation == "gift_create" and gift_rule == "activation":
        title = texts.CASHBACK_HISTORY_ACTIVATED_GIFT
    elif operation == "gift_create" and gift_rule == "new_activation":
        title = texts.CASHBACK_HISTORY_NEW_GIFT
    else:
        title = texts.CASHBACK_HISTORY_TITLE.format(operation=name)
    try:
        rate = float(meta["percent"])
        base = float(meta["base_rub"])
    except (KeyError, ValueError, TypeError, OverflowError):
        return title
    if not (isfinite(rate) and isfinite(base) and rate > 0 and base > 0):
        return title
    percent = str(rate).removesuffix(".0").replace(".", ",")
    amount = str(base).removesuffix(".0").replace(".", ",")
    return texts.CASHBACK_HISTORY_DETAILS.format(title=title, percent=percent, amount=amount)


def get_plural_form(num: int, form1: str, form2: str, form3: str) -> str:
    n = abs(num) % 100
    if 10 < n < 20:
        return form3
    return {1: form1, 2: form2, 3: form2, 4: form2}.get(n % 10, form3)


def format_months(months: int) -> str:
    if months <= 0:
        return "0 месяцев"
    return f"{months} {get_plural_form(months, 'месяц', 'месяца', 'месяцев')}"


def format_days(days: int) -> str:
    if days <= 0:
        return "0 дней"
    return f"{days} {get_plural_form(days, 'день', 'дня', 'дней')}"


def format_minutes(minutes: int) -> str:
    if minutes <= 0:
        return "0 минут"
    return f"{minutes} {get_plural_form(minutes, 'минута', 'минуты', 'минут')}"


def format_hours(hours: int) -> str:
    if hours <= 0:
        return "0 часов"
    return f"{hours} {get_plural_form(hours, 'час', 'часа', 'часов')}"


def format_duration_days(days: int) -> str:
    return format_months(days // 30) if days % 30 == 0 else format_days(days)


def get_referral_link(user_id: int) -> str:
    return f"https://t.me/{USERNAME_BOT}?start=referral_{user_id}"


def referral_rate_groups(base: dict[int, float | int]) -> list[tuple[str, dict[int, ReferralRate]]]:
    """Группирует действующие ставки для показа условий в боте и кабинете."""
    from core.settings.money_config import MONEY_CONFIG, get_referral_new_client_source

    strict = MONEY_CONFIG.get("REFERRAL_REWARD_NEW_ONLY") is True
    source = get_referral_new_client_source() if strict else "link_or_gift"
    groups = []
    if source in ("link", "link_or_gift"):
        groups.append((
            getattr(texts, "REFERRAL_SOURCE_LINK_LABEL", "Регистрация по реферальной ссылке"),
            effective_referral_rates(base, MONEY_CONFIG.get("REFERRAL_LINK_REWARD_RATES", "")),
        ))
    if source in ("gift", "link_or_gift"):
        groups.append((
            getattr(texts, "REFERRAL_SOURCE_GIFT_LABEL", "Регистрация по подарку с активацией"),
            effective_referral_rates(base, MONEY_CONFIG.get("REFERRAL_GIFT_REWARD_RATES", "")),
        ))
    if not strict:
        groups.append((
            getattr(texts, "REFERRAL_SOURCE_OTHER_LABEL", "Остальные приглашённые"),
            effective_referral_rates(base, ""),
        ))
    if len(groups) > 1 and all(rates == groups[0][1] for _, rates in groups[1:]):
        label = getattr(texts, "REFERRAL_SOURCE_BOTH_LABEL", "По ссылке или активированному подарку") if strict else ""
        return [(label, groups[0][1])]
    return groups


def referral_rate_label(rate: ReferralRate) -> str:
    """Форматирует ставку, сохраняя дробные проценты и копейки."""
    mode, value = rate
    if mode == "fixed" and value != value.to_integral_value():
        return f"{value:.2f} ₽".replace(".", ",")
    number = format(value.normalize(), "f").replace(".", ",")
    return f"{number}%" if mode == "percent" else f"{number} ₽"


def referral_gift_priority_rule() -> str:
    """Объясняет выбор ставки при совпадении двух источников."""
    return getattr(
        texts,
        "REFERRAL_GIFT_PRIORITY_RULE",
        "Если оба способа приглашения подтверждены, применяется ставка за регистрацию по подарку.",
    )


def referral_new_client_rule() -> str:
    """Возвращает условия начисления с учётом выбранного источника регистрации."""
    from core.settings.money_config import get_referral_new_client_source

    source = get_referral_new_client_source()
    if source == "link_or_gift":
        return getattr(
            texts,
            "REFERRAL_NEW_CLIENT_LINK_OR_GIFT_RULE",
            "Бонус начисляется с оплат клиентов, которые впервые зарегистрировались по реферальной ссылке пригласившего. "
            "Если клиент впервые зарегистрировался по его подарочной ссылке, для бонуса также нужна активация этого подарка.",
        )
    if source == "gift":
        return getattr(
            texts,
            "REFERRAL_NEW_CLIENT_GIFT_RULE",
            "Бонус начисляется только с оплат клиентов, которые впервые зарегистрировались по подарочной ссылке пригласившего "
            "и активировали именно этот подарок.",
        )
    return getattr(
        texts,
        "REFERRAL_NEW_CLIENT_RULE",
        "Бонус начисляется только с оплат клиентов, которые впервые зарегистрировались по реферальной ссылке пригласившего.",
    )


def get_telegram_gift_link(gift_id: str) -> str:
    return f"https://telegram.me/{USERNAME_BOT}?start=gift_{gift_id}"


def get_gift_link(user_id: int, gift_id: str) -> str:
    return get_telegram_gift_link(gift_id)


def get_site_gift_link(gift_id: str) -> str:
    """Ссылка на подарок на сайте, пустая при выключенном сайте."""
    from core.settings.web_config import get_site_url, is_web_enabled

    if not is_web_enabled():
        return ""
    site_url = get_site_url()
    if not site_url:
        return ""
    return f"{site_url}/gift/{gift_id}"


def build_renewal_done_text(
    tariff_name: str = "",
    traffic_limit: int = 0,
    device_limit: int = 0,
    expiry_date: str = "",
) -> str:
    """Собирает сообщение об успешном продлении по шаблону из файла текстов."""
    from handlers.utils import render_text
    from settings.texts import RENEWAL_DONE_TEXT, UNLIMITED_ROW_VALUE

    return render_text(
        RENEWAL_DONE_TEXT,
        tariff_name=tariff_name,
        traffic=f"{traffic_limit} ГБ" if traffic_limit else UNLIMITED_ROW_VALUE,
        devices=device_limit if device_limit else UNLIMITED_ROW_VALUE,
        expiry=expiry_date.replace(" года", "").strip(),
    )
