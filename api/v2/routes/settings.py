from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.admin_permissions import require_full_admin
from api.depends import get_session, verify_identity_admin
from api.v2.schemas import SettingResponse, SettingUpsert
from core.settings.autopay_locations import AUTOPAY_MANAGEMENT_OPTIONS
from core.settings.bonus_config import (
    BONUS_CONFIG,
    BONUS_HINTS,
    BONUS_MODES,
    BONUS_MODE_OPTIONS,
    BONUS_SECTION_DESCRIPTION,
    BONUS_SECTION_SLUG,
    BONUS_SECTION_TITLE,
    BONUS_TITLES,
    update_bonus_config,
)
from core.settings.buttons_config import BUTTONS_CONFIG, update_buttons_config
from core.settings.kassai_autopay_config import (
    KASSAI_AUTOPAY_CONFIG,
    KASSAI_AUTOPAY_SETTING_KEY,
    KASSAI_AUTOPAY_SETTING_LIMITS,
    update_kassai_autopay_config,
    validate_kassai_autopay_settings,
)
from core.settings.management_config import MANAGEMENT_CONFIG, update_management_config
from core.settings.modes_config import MODES_CONFIG, update_modes_config
from core.settings.money_config import CASHBACK_RATE_FIELDS, CASHBACK_WINDOW_FIELDS, MONEY_CONFIG, update_money_config
from core.settings.notifications_config import (
    ADMIN_ROUTE_LIMITS,
    NOTIFICATIONS_CONFIG,
    NotificationRouteError,
    update_notifications_config,
)
from core.settings.overpay_autopay_config import (
    OVERPAY_AUTOPAY_CONFIG,
    OVERPAY_AUTOPAY_SETTING_KEY,
    OVERPAY_AUTOPAY_SETTING_LIMITS,
    update_overpay_autopay_config,
    validate_overpay_autopay_settings,
)
from core.settings.payhot_autopay_config import (
    PAYHOT_AUTOPAY_CONFIG,
    PAYHOT_AUTOPAY_SETTING_KEY,
    PAYHOT_AUTOPAY_SETTING_LIMITS,
    update_payhot_autopay_config,
    validate_payhot_autopay_settings,
)
from core.settings.payments_config import PAYMENTS_CONFIG, update_payments_config
from core.settings.providers_order_config import PROVIDERS_ORDER, update_providers_order
from core.settings.remnawave_config import REMNAWAVE_CONFIG, update_remnawave_config
from core.settings.tariffs_config import TARIFFS_CONFIG, update_tariffs_config
from core.settings.web_config import WEB_CONFIG, refresh_web_config, update_web_config
from core.settings.yookassa_autopay_config import (
    AUTOPAY_SETTING_LIMITS,
    YOOKASSA_AUTOPAY_CONFIG,
    update_yookassa_autopay_config,
    validate_yookassa_autopay_settings,
)
from core.settings.yookassa_config import YOOKASSA_CONFIG, update_yookassa_config
from database.models import Setting
from database.settings import set_setting
from database.settings_cache import settings_cache
from handlers.admin.settings.settings_config import (
    ADMIN_NOTIFICATION_TITLES,
    ADMIN_ROUTE_TITLES,
    BUTTON_TITLES,
    GIFT_CASHBACK_RULE_TITLES,
    KASSAI_AUTOPAY_TITLES,
    MANAGEMENT_TITLES,
    MODES_TITLES,
    MONEY_FIELDS,
    NOTIFICATION_TIME_FIELDS,
    NOTIFICATION_TITLES,
    OVERPAY_AUTOPAY_TITLES,
    PAYHOT_AUTOPAY_TITLES,
    PAYMENT_CASHBOX_GROUPS,
    PAYMENT_CASHBOX_TITLES,
    PAYMENT_PROVIDER_TITLES,
    REFERRAL_NEW_CLIENT_SOURCE_TITLES,
    REMNAWAVE_TITLES,
    SINGLE_SUBSCRIPTION_TITLES,
    TARIFFS_TITLES,
    WEB_TITLES,
    YOOKASSA_AUTOPAY_TITLES,
    YOOKASSA_TITLES,
)
from handlers.admin.settings.settings_descriptions import (
    GIFT_CASHBACK_RULE_HINTS,
    KASSAI_AUTOPAY_SETTING_HINTS,
    OVERPAY_AUTOPAY_SETTING_HINTS,
    PAYHOT_AUTOPAY_SETTING_HINTS,
    REFERRAL_NEW_CLIENT_SOURCE_HINTS,
    SECTION_DESCRIPTIONS,
    SETTING_HINTS,
)


SETTING_INVALID_VALUE = "Некорректное значение настройки."
TRAFFIC_SETTINGS_INVALID = "Пороги должны быть целыми числами от 1 до 100; первый включённый порог — выше второго."


router = APIRouter()


class ConfigUpdatePayload(BaseModel):
    value: dict[str, Any] | None = None


@router.get("/", response_model=list[SettingResponse])
async def get_all_settings(identity=Depends(verify_identity_admin), session: AsyncSession = Depends(get_session)):
    """Возвращает настройки со свежей конфигурацией сайта."""
    web_config = await refresh_web_config(session)
    return [{**item, "value": web_config} if item["key"] == "WEB_CONFIG" else item for item in settings_cache.get_all()]


@router.get("/configs")
async def get_configs(identity=Depends(verify_identity_admin), session: AsyncSession = Depends(get_session)):
    """Возвращает текущие настройки по разделам."""
    web_config = await refresh_web_config(session)
    return {
        "payments": dict(PAYMENTS_CONFIG),
        "buttons": dict(BUTTONS_CONFIG),
        BONUS_SECTION_SLUG: dict(BONUS_CONFIG),
        "notifications": dict(NOTIFICATIONS_CONFIG),
        "modes": dict(MODES_CONFIG),
        "money": dict(MONEY_CONFIG),
        "providers_order": dict(PROVIDERS_ORDER),
        "tariffs": dict(TARIFFS_CONFIG),
        "web": web_config,
        "remnawave": dict(REMNAWAVE_CONFIG),
        "management": dict(MANAGEMENT_CONFIG),
        "yookassa": dict(YOOKASSA_CONFIG),
        "yookassa_autopay": {
            key: value for key, value in YOOKASSA_AUTOPAY_CONFIG.items() if key in YOOKASSA_AUTOPAY_TITLES
        },
        "kassai_autopay": dict(KASSAI_AUTOPAY_CONFIG),
        "overpay_autopay": dict(OVERPAY_AUTOPAY_CONFIG),
        "payhot_autopay": dict(PAYHOT_AUTOPAY_CONFIG),
    }


_CASHBACK_WINDOW_LABELS = {
    key: f"{boundary} · {MONEY_FIELDS[CASHBACK_RATE_FIELDS[operation]].removesuffix(' (%)')}"
    for operation, bounds in CASHBACK_WINDOW_FIELDS.items()
    for key, boundary in zip(bounds, ("Начало", "Окончание"), strict=True)
}

_SCHEMA_SECTIONS: list[tuple[str, str, dict, dict]] = [
    ("payments", "Кассы", PAYMENTS_CONFIG, PAYMENT_PROVIDER_TITLES),
    ("money", "Деньги", MONEY_CONFIG, {**MONEY_FIELDS, **_CASHBACK_WINDOW_LABELS}),
    ("buttons", "Кнопки", BUTTONS_CONFIG, BUTTON_TITLES),
    (
        "notifications",
        "Уведомления",
        NOTIFICATIONS_CONFIG,
        {**NOTIFICATION_TITLES, **ADMIN_NOTIFICATION_TITLES, **ADMIN_ROUTE_TITLES, **NOTIFICATION_TIME_FIELDS},
    ),
    ("modes", "Режимы", MODES_CONFIG, MODES_TITLES),
    ("tariffs", "Тарификация", TARIFFS_CONFIG, TARIFFS_TITLES),
    ("web", "Сайт", WEB_CONFIG, WEB_TITLES),
    (BONUS_SECTION_SLUG, BONUS_SECTION_TITLE, BONUS_CONFIG, BONUS_TITLES),
    ("remnawave", "Remnawave", REMNAWAVE_CONFIG, REMNAWAVE_TITLES),
    ("management", "Управление", MANAGEMENT_CONFIG, MANAGEMENT_TITLES),
]

_EXTRA_SECTION_DESCRIPTIONS: dict[str, str] = {BONUS_SECTION_SLUG: BONUS_SECTION_DESCRIPTION}

_SCHEMA_HIDDEN_KEYS = {
    "NODE_HEALTH_LAST_STATES",
    "CLIENT_CONNECTION_TARGETS",
    "SQUAD_INBOUNDS",
    "HOST_AUTO_DISABLED",
    "KEY_ADDONS_PRICE_BASE_MODE",
}

_FIELD_LABELS: dict[str, str] = {
    "CURRENCY_MODE": "Режим валют",
}

_FIELD_ENGLISH_LABELS = {
    "CASHBACK_GIFT_RULE": "Gift cashback timing",
    "REFERRAL_NEW_CLIENT_SOURCE": "How the new referral signed up",
    "REFERRAL_LINK_REWARD_RATES": "Rewards for referral links",
    "REFERRAL_GIFT_REWARD_RATES": "Rewards for gift links",
}

_FIELD_OPTIONS: dict[str, list[dict[str, str]]] = {
    "KEY_ADDONS_PACK_MODE": [
        {"value": "", "label": "Выключено"},
        {"value": "traffic", "label": "Только трафик"},
        {"value": "devices", "label": "Только устройства"},
        {"value": "all", "label": "Трафик и устройства"},
    ],
    "CASHBACK_MODE": [
        {"value": "payments", "label": "За пополнение баланса"},
        {"value": "purchases", "label": "За выбранные виды покупок"},
    ],
    "CASHBACK_GIFT_RULE": [
        {
            "value": rule,
            "label": GIFT_CASHBACK_RULE_TITLES[rule],
            "label_en": title,
            "description": GIFT_CASHBACK_RULE_HINTS[rule],
            "description_en": description,
        }
        for rule, title, description in (
            ("purchase", "At purchase", "To the sender as soon as the gift is paid for"),
            ("activation", "On redemption", "To the sender when any recipient redeems the gift"),
            (
                "new_activation",
                "On redemption by a new customer",
                "To the sender when a new customer signs up through this gift link and redeems the gift",
            ),
        )
    ],
    "REFERRAL_NEW_CLIENT_SOURCE": [
        {
            "value": source,
            "label": REFERRAL_NEW_CLIENT_SOURCE_TITLES[source],
            "label_en": title,
            "description": REFERRAL_NEW_CLIENT_SOURCE_HINTS[source],
            "description_en": description,
        }
        for source, title, description in (
            (
                "link_or_gift",
                "Referral or gift link",
                "The customer first signs up through the inviter’s referral or gift link. "
                "For a gift link, they must also redeem that gift.",
            ),
            ("link", "Referral link only", "The customer first signs up through the inviter’s referral link."),
            (
                "gift",
                "Gift link only",
                "The customer first signs up through the inviter’s gift link and redeems that gift.",
            ),
        )
    ],
    "CURRENCY_MODE": [
        {"value": "RUB", "label": "Только рубли"},
        {"value": "USD", "label": "Только доллары"},
        {"value": "RUB+USD", "label": "Рубли + доллары (два экрана)"},
        {"value": "RUB+USD_ONE_SCREEN", "label": "Рубли + доллары (один экран)"},
    ],
    "SITE_MODE": [
        {"value": "full", "label": "Полный сайт"},
        {"value": "cabinet_only", "label": "Только кабинет"},
        {"value": "webapp_only", "label": "Только веб-апп"},
    ],
    "DAILY_BONUS_MODE": BONUS_MODE_OPTIONS,
    "MANAGE_BUTTON_LOCATION": AUTOPAY_MANAGEMENT_OPTIONS,
}

_FIELD_NUMBER_LIMITS: dict[str, dict[str, int | float]] = {
    **{key: {"min": minimum, "max": maximum} for key, (minimum, maximum) in AUTOPAY_SETTING_LIMITS.items()},
    "SUBSCRIPTION_TRANSFER_PRICE": {"min": 0, "step": 1},
    "TARIFF_SWITCH_COOLDOWN_DAYS": {"min": 0, "step": 1},
    **{key: {"min": 0, "max": 100} for key in CASHBACK_RATE_FIELDS.values()},
}


def _field_type(value: Any) -> str | None:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int | float):
        return "number"
    if isinstance(value, str):
        return "text" if "\n" in value or len(value) > 80 else "string"
    return None


def _schema_fields(config: dict, titles: dict, scope: str | None = None) -> list[dict[str, Any]]:
    """Описывает поля раздела и место их сохранения."""
    fields = []
    for key, value in config.items():
        if key in _SCHEMA_HIDDEN_KEYS:
            continue
        options = _FIELD_OPTIONS.get(key)
        if key not in titles and options is None:
            continue
        if key == "QUICK_AMOUNTS" and isinstance(value, list | tuple):
            value = ", ".join(str(amount) for amount in value)
        if scope == "yookassa" and key in {"PAGE_TEST_USERS", "PAGE_METHODS"} and isinstance(value, list | tuple):
            value = ", ".join(str(item) for item in value)
        if key == "CASHBACK" and isinstance(value, bool):
            value = int(value)
        if key.startswith("CASHBACK_") and key.endswith(("_START_AT", "_END_AT")):
            value = value or ""
        field_type = "enum" if options else _field_type(value)
        if key.startswith("EMAIL_") and key.endswith(("_BODY", "_TEMPLATE")):
            field_type = "text"
        if scope == "yookassa" and key == "MARKUP_PERCENT":
            field_type = "number"
        if field_type is None:
            continue
        field: dict[str, Any] = {
            "key": key,
            "label": titles.get(key) or _FIELD_LABELS.get(key, key),
            "type": field_type,
            "value": value,
        }
        if scope:
            field["scope"] = scope
        if scope == "yookassa" and key == "MARKUP_PERCENT":
            field.update(min=0, max=100)
        if scope == "yookassa" and key == "PAGE_LINK_TTL_MINUTES":
            field.update(min=1, max=1440, step=1)
        field.update(_FIELD_NUMBER_LIMITS.get(key, {}))
        if key in ADMIN_ROUTE_LIMITS:
            minimum, maximum = ADMIN_ROUTE_LIMITS[key]
            field.update(min=minimum, max=maximum, step=1)
        if scope == "kassai_autopay" and key in KASSAI_AUTOPAY_SETTING_LIMITS:
            minimum, maximum = KASSAI_AUTOPAY_SETTING_LIMITS[key]
            field.update(min=minimum, max=maximum)
        if scope == "overpay_autopay" and key in OVERPAY_AUTOPAY_SETTING_LIMITS:
            minimum, maximum = OVERPAY_AUTOPAY_SETTING_LIMITS[key]
            field.update(min=minimum, max=maximum)
        if scope == "payhot_autopay" and key in PAYHOT_AUTOPAY_SETTING_LIMITS:
            minimum, maximum = PAYHOT_AUTOPAY_SETTING_LIMITS[key]
            field.update(min=minimum, max=maximum)
        hint = SETTING_HINTS.get(key) or BONUS_HINTS.get(key)
        if scope == "kassai_autopay":
            hint = KASSAI_AUTOPAY_SETTING_HINTS.get(key)
        if scope == "overpay_autopay":
            hint = OVERPAY_AUTOPAY_SETTING_HINTS.get(key)
        if scope == "payhot_autopay":
            hint = PAYHOT_AUTOPAY_SETTING_HINTS.get(key)
        if hint:
            field["hint"] = hint
        if key in _FIELD_ENGLISH_LABELS:
            field["label_en"] = _FIELD_ENGLISH_LABELS[key]
        if options:
            field["options"] = options
        fields.append(field)
    return fields


@router.get("/schema")
async def get_settings_schema(identity=Depends(verify_identity_admin), session: AsyncSession = Depends(get_session)):
    """Возвращает схему настроек веб-админки."""
    await refresh_web_config(session)
    sections = []
    for scope, title, config, titles in _SCHEMA_SECTIONS:
        fields = _schema_fields(config, titles)
        section = {
            "scope": scope,
            "title": title,
            "description": SECTION_DESCRIPTIONS.get(scope) or _EXTRA_SECTION_DESCRIPTIONS.get(scope, ""),
            "fields": fields,
        }
        if scope == "payments":
            section["fields"] = []
            children = []
            for cashbox, providers in PAYMENT_CASHBOX_GROUPS.items():
                cashbox_fields = _schema_fields(
                    {key: PAYMENTS_CONFIG[key] for key in providers if key in PAYMENTS_CONFIG},
                    PAYMENT_PROVIDER_TITLES,
                    "payments",
                )
                description = ""
                if cashbox == "YOOKASSA":
                    cashbox_fields.extend(_schema_fields(YOOKASSA_CONFIG, YOOKASSA_TITLES, "yookassa"))
                    cashbox_fields.extend(
                        _schema_fields(YOOKASSA_AUTOPAY_CONFIG, YOOKASSA_AUTOPAY_TITLES, "yookassa_autopay")
                    )
                    description = SECTION_DESCRIPTIONS.get("yookassa", "")
                elif cashbox == "KASSAI":
                    cashbox_fields.extend(
                        _schema_fields(KASSAI_AUTOPAY_CONFIG, KASSAI_AUTOPAY_TITLES, "kassai_autopay")
                    )
                    description = SECTION_DESCRIPTIONS.get("kassai", "")
                elif cashbox == "OVERPAY":
                    cashbox_fields.extend(
                        _schema_fields(OVERPAY_AUTOPAY_CONFIG, OVERPAY_AUTOPAY_TITLES, "overpay_autopay")
                    )
                    description = SECTION_DESCRIPTIONS.get("overpay", "")
                elif cashbox == "PAYHOT":
                    cashbox_fields.extend(
                        _schema_fields(PAYHOT_AUTOPAY_CONFIG, PAYHOT_AUTOPAY_TITLES, "payhot_autopay")
                    )
                    description = SECTION_DESCRIPTIONS.get("payhot", "")
                children.append({
                    "scope": f"payment_cashbox_{cashbox.lower()}",
                    "title": PAYMENT_CASHBOX_TITLES[cashbox],
                    "description": description,
                    "fields": cashbox_fields,
                })
            section["children"] = children
        elif scope == "modes":
            section["fields"] = [field for field in fields if field["key"] not in SINGLE_SUBSCRIPTION_TITLES]
            section["children"] = [
                {
                    "scope": "single_subscription",
                    "title": MODES_TITLES["SINGLE_SUBSCRIPTION_MODE"],
                    "description": SETTING_HINTS["SINGLE_SUBSCRIPTION_OPEN_PROFILE"],
                    "enabledKey": "SINGLE_SUBSCRIPTION_MODE",
                    "fields": _schema_fields(
                        {key: MODES_CONFIG[key] for key in SINGLE_SUBSCRIPTION_TITLES if key in MODES_CONFIG},
                        SINGLE_SUBSCRIPTION_TITLES,
                        "modes",
                    ),
                }
            ]
        sections.append(section)
    return {"sections": sections}


@router.post("/configs/{scope}")
async def update_config_scope(
    scope: str,
    payload: ConfigUpdatePayload,
    identity=Depends(verify_identity_admin),
    session: AsyncSession = Depends(get_session),
):
    """Сохраняет настройки выбранного раздела."""
    data = dict(payload.value or {})
    normalized = scope.strip().lower().replace("-", "_")
    if normalized == "payments":
        if {"KASSAI_AUTOPAY", "OVERPAY_AUTOPAY", "PAYHOT_AUTOPAY"}.intersection(data):
            if any(
                not isinstance(data[key], bool)
                for key in ("KASSAI_AUTOPAY", "OVERPAY_AUTOPAY", "PAYHOT_AUTOPAY")
                if key in data
            ):
                raise HTTPException(status_code=400, detail=SETTING_INVALID_VALUE)
            await require_full_admin(session, identity)
        cleaned = {**PAYMENTS_CONFIG, **{key: bool(value) for key, value in data.items()}}
        await update_payments_config(session, cleaned)
        return {"payments": dict(PAYMENTS_CONFIG)}
    if normalized == "buttons":
        cleaned = {**BUTTONS_CONFIG, **{key: bool(value) for key, value in data.items()}}
        await update_buttons_config(session, cleaned)
        return {"buttons": dict(BUTTONS_CONFIG)}
    if normalized == "notifications":
        if any(key in data and data[key] != NOTIFICATIONS_CONFIG.get(key, 0) for key in ADMIN_ROUTE_LIMITS):
            await require_full_admin(session, identity)
        boolean_keys = {*NOTIFICATION_TITLES, *ADMIN_NOTIFICATION_TITLES}
        if any(key in boolean_keys and not isinstance(value, bool) for key, value in data.items()):
            raise HTTPException(status_code=400, detail=SETTING_INVALID_VALUE)
        try:
            await update_notifications_config(session, data)
        except NotificationRouteError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=TRAFFIC_SETTINGS_INVALID) from exc
        return {"notifications": dict(NOTIFICATIONS_CONFIG)}
    if normalized == "yookassa":
        if any(key in data and not isinstance(data[key], bool) for key in ("MARKUP_ENABLED", "PAGE_ENABLED")):
            raise HTTPException(status_code=400, detail=SETTING_INVALID_VALUE)
        try:
            await update_yookassa_config(session, data)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"yookassa": dict(YOOKASSA_CONFIG)}
    if normalized == "yookassa_autopay":
        await require_full_admin(session, identity)
        if any(key not in YOOKASSA_AUTOPAY_TITLES for key in data):
            raise HTTPException(status_code=400, detail=SETTING_INVALID_VALUE)
        try:
            values = validate_yookassa_autopay_settings(data)
            await update_yookassa_autopay_config(session, values)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "yookassa_autopay": {
                key: value for key, value in YOOKASSA_AUTOPAY_CONFIG.items() if key in YOOKASSA_AUTOPAY_TITLES
            }
        }
    if normalized == "kassai_autopay":
        await require_full_admin(session, identity)
        try:
            values = validate_kassai_autopay_settings(data)
            await update_kassai_autopay_config(session, values)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"kassai_autopay": dict(KASSAI_AUTOPAY_CONFIG)}
    if normalized == "overpay_autopay":
        await require_full_admin(session, identity)
        try:
            values = validate_overpay_autopay_settings(data)
            await update_overpay_autopay_config(session, values)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"overpay_autopay": dict(OVERPAY_AUTOPAY_CONFIG)}
    if normalized == "payhot_autopay":
        await require_full_admin(session, identity)
        try:
            values = validate_payhot_autopay_settings(data)
            await update_payhot_autopay_config(session, values)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"payhot_autopay": dict(PAYHOT_AUTOPAY_CONFIG)}
    if normalized == "modes":
        if "SINGLE_SUBSCRIPTION_OPEN_PROFILE" in data and not isinstance(
            data["SINGLE_SUBSCRIPTION_OPEN_PROFILE"], bool
        ):
            raise HTTPException(status_code=400, detail=SETTING_INVALID_VALUE)
        cleaned = {**MODES_CONFIG, **{key: bool(value) for key, value in data.items()}}
        await update_modes_config(session, cleaned)
        return {"modes": dict(MODES_CONFIG)}
    if normalized == "money":
        try:
            await update_money_config(session, data)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"money": dict(MONEY_CONFIG)}
    if normalized == "providers_order":
        cleaned: dict[str, int] = {}
        for key, value in data.items():
            try:
                cleaned[key] = int(value)
            except (TypeError, ValueError):
                continue
        await update_providers_order(session, cleaned)
        return {"providers_order": dict(PROVIDERS_ORDER)}
    if normalized == "tariffs":
        cleaned = {**TARIFFS_CONFIG, **data}
        if "ALLOW_DOWNGRADE" in cleaned:
            cleaned["ALLOW_DOWNGRADE"] = bool(cleaned.get("ALLOW_DOWNGRADE"))
        if "KEY_ADDONS_RECALC_PRICE" in cleaned:
            cleaned["KEY_ADDONS_RECALC_PRICE"] = bool(cleaned.get("KEY_ADDONS_RECALC_PRICE"))
        if "KEY_ADDONS_PACK_MODE" in cleaned:
            mode = str(cleaned.get("KEY_ADDONS_PACK_MODE") or "").strip().lower()
            cleaned["KEY_ADDONS_PACK_MODE"] = mode if mode in {"", "traffic", "devices", "all"} else ""
        try:
            await update_tariffs_config(session, cleaned)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"tariffs": dict(TARIFFS_CONFIG)}
    if normalized == BONUS_SECTION_SLUG:
        merged = dict(BONUS_CONFIG)
        merged.update(data)
        merged["DAILY_BONUS_ENABLED"] = bool(merged.get("DAILY_BONUS_ENABLED"))
        merged["DAILY_BONUS_REQUIRE_SUBSCRIPTION"] = bool(merged.get("DAILY_BONUS_REQUIRE_SUBSCRIPTION"))
        merged["DAILY_BONUS_STREAK_RESTART"] = bool(merged.get("DAILY_BONUS_STREAK_RESTART"))
        mode = str(merged.get("DAILY_BONUS_MODE") or "fixed").strip().lower()
        merged["DAILY_BONUS_MODE"] = mode if mode in BONUS_MODES else "fixed"
        await update_bonus_config(session, merged)
        return {BONUS_SECTION_SLUG: dict(BONUS_CONFIG)}
    if normalized == "web":
        if "EMAIL_BINDING_REMINDER_ENABLED" in data and not isinstance(data["EMAIL_BINDING_REMINDER_ENABLED"], bool):
            raise HTTPException(
                status_code=400, detail="Включение напоминания о почте должно быть логическим значением"
            )
        if "EMAIL_BINDING_REMINDER_INTERVAL_DAYS" in data:
            interval = data["EMAIL_BINDING_REMINDER_INTERVAL_DAYS"]
            if isinstance(interval, bool) or not isinstance(interval, int) or not 1 <= interval <= 365:
                raise HTTPException(
                    status_code=400, detail="Интервал напоминания о почте: целое число от 1 до 365 дней"
                )
        await update_web_config(session, data)
        return {"web": dict(WEB_CONFIG)}
    if normalized == "remnawave":
        if "AUTO_MAINTENANCE_ENABLED" in data and not isinstance(data["AUTO_MAINTENANCE_ENABLED"], bool):
            raise HTTPException(status_code=400, detail="Для автотехрежима укажите логическое значение")
        merged = dict(REMNAWAVE_CONFIG)
        merged.update({k: v for k, v in data.items() if k not in _SCHEMA_HIDDEN_KEYS})
        await update_remnawave_config(session, merged)
        return {"remnawave": dict(REMNAWAVE_CONFIG)}
    if normalized == "management":
        if "ADMIN_GRANULAR_PERMISSIONS_ENABLED" in data and not isinstance(
            data["ADMIN_GRANULAR_PERMISSIONS_ENABLED"], bool
        ):
            raise HTTPException(status_code=400, detail=SETTING_INVALID_VALUE)
        merged = dict(MANAGEMENT_CONFIG)
        merged.update(data)
        await update_management_config(session, merged)
        return {"management": dict(MANAGEMENT_CONFIG)}
    raise HTTPException(status_code=404, detail="Unsupported config scope")


@router.get("/{key}", response_model=SettingResponse)
async def get_setting_by_key(
    key: str, identity=Depends(verify_identity_admin), session: AsyncSession = Depends(get_session)
):
    """Возвращает настройку и свежую конфигурацию сайта."""
    from api.shared.settings import read_setting

    return await read_setting(key, session, settings_cache, refresh_web_config)


@router.post("/{key}", response_model=SettingResponse)
async def upsert_setting(
    key: str,
    payload: SettingUpsert,
    identity=Depends(verify_identity_admin),
    session: AsyncSession = Depends(get_session),
):
    """Создание или обновление настройки по ключу."""
    if key in {"MONEY_CONFIG", "YOOKASSA_CONFIG"}:
        if not isinstance(payload.value, dict):
            raise HTTPException(status_code=400, detail=SETTING_INVALID_VALUE)
        try:
            if key == "MONEY_CONFIG":
                return await update_money_config(session, payload.value, replace=True, description=payload.description)
            await update_yookassa_config(session, payload.value)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        result = await session.execute(select(Setting).where(Setting.key == key))
        obj = result.scalar_one()
        if payload.description is not None:
            obj.description = payload.description
        return obj
    if key == "WEB_CONFIG":
        if not isinstance(payload.value, dict):
            raise HTTPException(status_code=400, detail=SETTING_INVALID_VALUE)
        await update_web_config(session, payload.value)
        result = await session.execute(select(Setting).where(Setting.key == key))
        obj = result.scalar_one()
        if payload.description is not None:
            obj.description = payload.description
        return obj
    if key == "TARIFFS_CONFIG":
        if not isinstance(payload.value, dict):
            raise HTTPException(status_code=400, detail=SETTING_INVALID_VALUE)
        try:
            await update_tariffs_config(session, {**TARIFFS_CONFIG, **payload.value})
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        result = await session.execute(select(Setting).where(Setting.key == key))
        return result.scalar_one()
    if key in {KASSAI_AUTOPAY_SETTING_KEY, OVERPAY_AUTOPAY_SETTING_KEY, PAYHOT_AUTOPAY_SETTING_KEY}:
        await require_full_admin(session, identity)
        try:
            update_config = {
                KASSAI_AUTOPAY_SETTING_KEY: update_kassai_autopay_config,
                OVERPAY_AUTOPAY_SETTING_KEY: update_overpay_autopay_config,
                PAYHOT_AUTOPAY_SETTING_KEY: update_payhot_autopay_config,
            }[key]
            await update_config(session, payload.value)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        result = await session.execute(select(Setting).where(Setting.key == key))
        return result.scalar_one()
    elif key == "PAYMENTS_CONFIG":
        values = payload.value
        if not isinstance(values, dict):
            raise HTTPException(status_code=400, detail=SETTING_INVALID_VALUE)
        recurring = ("KASSAI_AUTOPAY", "OVERPAY_AUTOPAY", "PAYHOT_AUTOPAY")
        if any(key in values and not isinstance(values[key], bool) for key in recurring):
            raise HTTPException(status_code=400, detail=SETTING_INVALID_VALUE)
        if any(values.get(key, False) != PAYMENTS_CONFIG.get(key, False) for key in recurring):
            await require_full_admin(session, identity)
    obj = await set_setting(
        session=session,
        key=key,
        value=payload.value,
        description=payload.description,
    )
    await session.refresh(obj)
    settings_cache.update(
        key,
        obj.value,
        obj.description,
        created_at=getattr(obj, "created_at", None),
        updated_at=getattr(obj, "updated_at", None),
    )
    return obj


@router.delete("/{key}", response_model=dict)
async def delete_setting(
    key: str,
    identity=Depends(verify_identity_admin),
    session: AsyncSession = Depends(get_session),
):
    """Удаление настройки по ключу."""
    if key in {KASSAI_AUTOPAY_SETTING_KEY, OVERPAY_AUTOPAY_SETTING_KEY, PAYHOT_AUTOPAY_SETTING_KEY, "PAYMENTS_CONFIG"}:
        await require_full_admin(session, identity)
    result = await session.execute(select(Setting).where(Setting.key == key))
    obj = result.scalar_one_or_none()
    if not obj:
        raise HTTPException(status_code=404, detail="Setting not found")
    await session.delete(obj)
    settings_cache.delete(key)
    return {"detail": "Setting deleted"}
