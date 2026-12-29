from __future__ import annotations

import copy
import uuid

from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from math import ceil

from sqlalchemy.ext.asyncio import AsyncSession

from core.client_origin import ORIGIN_BOT, client_origin
from core.settings.kassai_autopay_config import KASSAI_AUTOPAY_CONFIG
from core.settings.modes_config import MODES_CONFIG
from core.settings.notifications_config import NOTIFICATIONS_CONFIG
from core.settings.overpay_autopay_config import OVERPAY_AUTOPAY_CONFIG
from core.settings.payhot_autopay_config import PAYHOT_AUTOPAY_CONFIG
from core.settings.tariffs_config import TARIFFS_CONFIG, normalize_tariff_config
from core.settings.yookassa_autopay_config import YOOKASSA_AUTOPAY_CONFIG
from database.access.resolution import UserId
from database.coupons import check_coupon_usage, mark_coupon_used
from database.keys import get_key_by_server, get_key_by_user_and_email, get_key_for_checkout, save_key_config_with_mode
from database.payments import gift_order_metadata, trial_order_metadata
from database.subscription_events import record_subscription_event
from database.tariffs import get_tariff_by_id
from database.temporary_data import clear_temporary_data, get_temporary_data
from database.users import get_balance, get_checkout_balance, get_trial, update_balance
from services.addons import addon_tariff_config, calc_pack_full_price_rub, get_pack_flags
from services.clusters import select_cluster
from services.coupons import resolve_percent_coupon_soft
from services.errors import InsufficientFundsError, ValidationError
from services.gifts import create_gift
from services.keys import compute_renewal_quote, create_vpn_key_headless, execute_renewal, normalize_expiry_ms
from services.operations import renew_key_in_cluster
from services.payments import record_paid_purchase
from services.payments.addons_receipt import prepare_addons_receipt
from services.payments.balance_topup_receipt import balance_topup_metadata
from services.payments.gift_receipt import apply_paid_gift
from services.renewal_access import resolve_key_renewal_scope
from services.tariffs import calculate_config_price
from services.tariffs.cooldown import get_tariff_cooldown_remaining
from services.tariffs.pricing import ConfigOptionRejected, ensure_allowed_config
from services.tariffs.renewal_groups import DEFAULT_RENEWAL_FORBIDDEN_GROUPS
from services.tariffs.renewal_window import is_renewal_available
from services.tariffs.tariff_display import GB, get_effective_limits_for_key, resolve_key_traffic_limit_gb
from services.tariffs.visibility import is_tariff_visible_for
from settings.config import NOTIFY_EXTRA_DAYS, TRIAL_TIME_DISABLE
from settings.texts import RENEWAL_NOT_YET_AVAILABLE, RENEWAL_PAID_TARIFF_UNAVAILABLE


_FLOW_STATES = {
    "tariff_purchase": "waiting_for_payment",
    "trial_purchase": "waiting_for_payment",
    "key_renewal": "waiting_for_renewal_payment",
    "key_addons": "waiting_for_addons_payment",
    "gift_create": "waiting_for_gift_payment",
}


def checkout_flow(intent: dict) -> str:
    """Определяет вид исполненной операции по сохранённому состоянию."""
    state = intent.get("state")
    if state == "waiting_for_payment":
        flow = str((intent.get("data") or {}).get("payment_flow") or "").strip().lower()
        return flow if flow in {"trial_purchase", "gift_create"} else "tariff_purchase"
    return {
        "waiting_for_renewal_payment": "key_renewal",
        "waiting_for_addons_payment": "key_addons",
        "waiting_for_gift_payment": "gift_create",
    }.get(state, "balance_topup")


def checkout_operation_metadata(checkout: dict | None) -> dict:
    """Привязывает счёт автоплатежа к веб-заказу до перехода в кассу."""
    data = (checkout or {}).get("data") or {}
    if data.get("addons_operation_id"):
        return {"addons_operation_id": data["addons_operation_id"]}
    if data.get("gift_create_operation_id"):
        return gift_order_metadata(data)
    if data.get("trial_operation_id"):
        return trial_order_metadata(data)
    return balance_topup_metadata(data)


def checkout_key_snapshot(key) -> dict:
    """Фиксирует параметры подписки, от которых зависела цена."""
    fields = (
        "client_id",
        "email",
        "server_id",
        "expiry_time",
        "tariff_id",
        "selected_device_limit",
        "selected_traffic_limit",
        "selected_price_rub",
        "current_device_limit",
        "current_traffic_limit",
        "is_frozen",
    )
    snapshot = {field: getattr(key, field, None) for field in fields}
    revision = getattr(key, "cashback_basis_revision", None)
    if isinstance(revision, str):
        snapshot["cashback_basis_revision"] = revision
    return snapshot


def validate_trial_purchase_flow(tariff: dict, flow: str) -> None:
    """Запрещает покупку пробного тарифа вне пробного оформления."""
    is_trial_tariff = str(tariff.get("group_code") or "").strip() == "trial"
    if is_trial_tariff and flow != "trial_purchase":
        raise ValidationError("Пробный тариф доступен только через активацию пробного периода")
    if flow == "trial_purchase" and not is_trial_tariff:
        raise ValidationError("Пробный тариф не найден")


async def validate_trial_checkout(
    session: AsyncSession, user_id: UserId, tariff: dict, flow: str, *, enforce_availability: bool = True
) -> None:
    """Проверяет доступность пробного оформления до создания счёта."""
    validate_trial_purchase_flow(tariff, flow)
    if flow != "trial_purchase":
        return
    disabled = bool(MODES_CONFIG.get("TRIAL_TIME_DISABLED", TRIAL_TIME_DISABLE))
    if client_origin() != ORIGIN_BOT:
        disabled = disabled or bool(MODES_CONFIG.get("WEB_TRIAL_DISABLED", False))
    if enforce_availability and (disabled or not tariff.get("is_active", True)):
        raise ValidationError("Пробный период недоступен")
    if await get_trial(session, user_id) not in (0, -1):
        raise ValidationError("Пробный период уже использован")


async def prepare_checkout_completion(session: AsyncSession, user_id: UserId, intent: dict) -> dict:
    """Проверяет оплаченные условия перед выдачей под блокировкой владельца."""
    intent = copy.deepcopy(intent)
    data = intent.get("data") or {}
    state = intent.get("state")
    if state == "balance_topup" or not state:
        return intent
    coupon_id = data.get("coupon_id")
    if coupon_id is not None and await check_coupon_usage(session, int(coupon_id), user_id):
        raise ValidationError("Купон уже использован; оплата оставлена на балансе")
    if state in {"waiting_for_renewal_payment", "waiting_for_addons_payment"}:
        expected = intent.get("key_snapshot")
        key = await get_key_for_checkout(session, user_id, client_id=data.get("client_id"), email=data.get("email"))
        if key is None or key.is_frozen:
            raise ValidationError("Оплаченная подписка недоступна; оплата оставлена на балансе")
        if isinstance(expected, dict) and checkout_key_snapshot(key) != expected:
            raise ValidationError("Подписка изменилась после создания счёта; оплата оставлена на балансе")
        now_ms = int(datetime.now(UTC).timestamp() * 1000)
        if state == "waiting_for_renewal_payment":
            tariff_id = _optional_int(data.get("tariff_id"))
            tariff = await get_tariff_by_id(session, tariff_id) if tariff_id else None
            if not tariff or not tariff.get("is_active", True):
                raise ValidationError(RENEWAL_PAID_TARIFF_UNAVAILABLE)
            await resolve_key_renewal_scope(session, key, tariff)
            if data.get("renewal_is_switch") is False:
                duration = int(data.get("renewal_duration_days") or 0)
                if duration <= 0:
                    raise ValidationError("В оплаченном продлении отсутствует срок подписки")
                data["new_expiry_time"] = max(normalize_expiry_ms(key.expiry_time), now_ms) + duration * 86400000
            elif int(data.get("new_expiry_time") or 0) <= now_ms:
                raise ValidationError("Срок оплаченной смены тарифа истёк; оплата оставлена на балансе")
        elif normalize_expiry_ms(key.expiry_time) <= now_ms:
            raise ValidationError("Подписка для покупки дополнений истекла; оплата оставлена на балансе")
    if state == "waiting_for_payment":
        if data.get("payment_flow") == "trial_purchase" and await get_trial(session, user_id) not in (0, -1):
            raise ValidationError("Пробный период уже использован; оплата оставлена на балансе")
        tariff = await get_tariff_by_id(session, int(data["tariff_id"]))
        if not tariff:
            raise ValidationError("Оплаченный тариф удалён; оплата оставлена на балансе")
        validate_trial_purchase_flow(tariff, data.get("payment_flow") or "tariff_purchase")
        if (
            await get_tariff_cooldown_remaining(
                session, user_id, int(data["tariff_id"]), int(tariff.get("cooldown_days") or 0)
            )
            > 0
        ):
            raise ValidationError("Повторная покупка тарифа временно недоступна; оплата оставлена на балансе")
        duration = int(data.get("selected_duration_days") or 0)
        if duration <= 0:
            raise ValidationError("В оплаченном тарифе отсутствует срок подписки")
        data["new_expiry_time"] = int(datetime.now(UTC).timestamp() * 1000) + duration * 86400000
    return intent


def _optional_int(value):
    if value in (None, ""):
        return None
    try:
        number = Decimal(str(value))
        if not number.is_finite() or number != number.to_integral_value():
            raise ValueError
        return int(number)
    except (InvalidOperation, TypeError, ValueError, OverflowError) as exc:
        raise ValidationError("Некорректное целое значение в условиях оплаты") from exc


def _validate_choices(tariff: dict, devices: int | None, traffic: int | None):
    cfg = normalize_tariff_config(tariff)
    for value, field in ((devices, "device_options"), (traffic, "traffic_options_gb")):
        if value is None:
            continue
        options = cfg.get(field) or []
        if value < 0 or (options and value not in [int(option) for option in options]):
            raise ValidationError("Выбранная конфигурация тарифа недоступна")
        if not options:
            fixed = tariff.get("device_limit" if field == "device_options" else "traffic_limit")
            if value != int(fixed or 0):
                raise ValidationError("Тариф не поддерживает выбранную конфигурацию")


def autopay_terms_for_tariff(
    tariff: dict, devices: int | None, traffic: int | None, *, provider_id: str = "YOOKASSA_AUTOPAY"
) -> dict | None:
    """Рассчитывает сумму и период автоплатежа по тарифу."""
    if str(tariff.get("group_code") or "").strip() in DEFAULT_RENEWAL_FORBIDDEN_GROUPS:
        return None
    full_price = calculate_config_price(tariff, devices, traffic)
    config = {
        "YOOKASSA_AUTOPAY": YOOKASSA_AUTOPAY_CONFIG,
        "KASSAI_AUTOPAY": KASSAI_AUTOPAY_CONFIG,
        "OVERPAY_AUTOPAY": OVERPAY_AUTOPAY_CONFIG,
        "PAYHOT_AUTOPAY": PAYHOT_AUTOPAY_CONFIG,
    }.get(provider_id, YOOKASSA_AUTOPAY_CONFIG)
    discount = max(0, min(100, float(config.get("AUTOPAY_DISCOUNT_PERCENT", 0))))
    period = int(tariff.get("duration_days") or 0)
    factor = (Decimal("100") - Decimal(str(discount))) / Decimal("100")
    amount = float((Decimal(str(full_price)) * factor).quantize(Decimal("0.01")))
    return {"amount": amount, "period_days": period} if period > 0 and amount > 0 else None


async def preview_checkout_autopay_terms(
    session: AsyncSession, user_id: int, metadata: dict, *, provider_id: str = "YOOKASSA_AUTOPAY"
) -> dict | None:
    snapshot = metadata.get("checkout_intent") or {}
    data = {**(snapshot.get("data") or {}), **metadata}
    if data.get("payment_flow") not in {"tariff_purchase", "key_renewal"}:
        return None
    tariff_id = _optional_int(data.get("tariff_id"))
    tariff = await get_tariff_by_id(session, tariff_id) if tariff_id else None
    if not tariff:
        raise ValidationError("Тариф не найден")
    devices = _optional_int(data.get("selected_device_limit"))
    traffic = _optional_int(
        data.get("selected_traffic_gb", data.get("selected_traffic_limit_gb", data.get("selected_traffic_limit")))
    )
    if data.get("payment_flow") == "key_renewal":
        key = await get_key_by_server(session, UserId(user_id), str(data.get("client_id") or ""))
        if not key or key.is_frozen:
            raise ValidationError("Подписка не найдена")
        devices = devices if devices is not None else key.selected_device_limit
        traffic = traffic if traffic is not None else key.selected_traffic_limit
    _validate_choices(tariff, devices, traffic)
    return autopay_terms_for_tariff(tariff, devices, traffic, provider_id=provider_id)


async def freeze_checkout_intent(
    session: AsyncSession,
    user_id: int,
    metadata: dict | None,
    amount: float,
    *,
    trusted_legacy: bool = False,
    enforce_renewal_window: bool = True,
    enforce_trial_availability: bool = True,
) -> dict:
    """Фиксирует условия оплачиваемой операции по серверным ценам."""
    user_id = UserId(user_id)
    meta = copy.deepcopy(metadata or {})
    if meta.get("balance_topup_operation_id") and (topup := balance_topup_metadata(meta)):
        return {"state": "balance_topup", "data": topup}
    snapshot = meta.pop("checkout_intent", None)
    if isinstance(snapshot, dict) and isinstance(snapshot.get("data"), dict):
        meta = {**snapshot["data"], **meta}
    web_addons = "addons_operation_id" in meta
    web_gift = "gift_create_operation_id" in meta
    web_trial = "trial_operation_id" in meta
    bound = web_addons or web_gift or web_trial
    temp = None if bound else await get_temporary_data(session, user_id)
    if temp and {"addons_operation_id", "gift_create_operation_id", "trial_operation_id"}.intersection(
        temp.get("data") or {}
    ):
        temp = None
    flow = str(meta.get("payment_flow") or "").strip().lower()
    if web_trial and (flow != "trial_purchase" or web_addons or web_gift):
        raise ValidationError("Некорректные данные пробного периода")
    if web_gift and (flow != "gift_create" or web_addons):
        raise ValidationError("Некорректные данные покупки подарка")
    if not flow and temp:
        flow = {
            "waiting_for_payment": (temp.get("data") or {}).get("payment_flow", "tariff_purchase"),
            "waiting_for_renewal_payment": "key_renewal",
            "waiting_for_addons_payment": "key_addons",
            "waiting_for_gift_payment": "gift_create",
        }.get(temp.get("state"), "balance_topup")
    if flow not in _FLOW_STATES:
        return {"state": "balance_topup", "data": {"payment_flow": "balance_topup"}}

    state = _FLOW_STATES[flow]
    data = copy.deepcopy((temp or {}).get("data") or {}) if temp and temp.get("state") == state and not snapshot else {}
    data.update(meta)
    legacy_cost = _optional_int(data.get("cost", data.get("selected_price_rub"))) if trusted_legacy else None
    legacy_expiry = _optional_int(data.get("new_expiry_time")) if trusted_legacy else None
    legacy_terms = {
        name: data[name]
        for name in ("selected_price_rub", "total_gb", "coupon_id")
        if trusted_legacy and data.get(name) not in (None, "")
    }
    legacy_duration = _optional_int(data.get("selected_duration_days")) if trusted_legacy else None
    data["payment_flow"] = flow
    data["required_amount"] = float(amount)
    data["selected_traffic_limit_gb"] = data.get(
        "selected_traffic_gb", data.get("selected_traffic_limit_gb", data.get("selected_traffic_limit"))
    )
    if flow == "key_addons" and data.get("include_traffic") is False:
        data["selected_traffic_limit_gb"] = None
        data["selected_traffic_gb"] = None
    tariff_id = _optional_int(data.get("tariff_id"))
    tariff = await get_tariff_by_id(session, tariff_id) if tariff_id else None
    if not tariff:
        raise ValidationError("Тариф не найден")
    devices = _optional_int(data.get("selected_device_limit"))
    traffic = _optional_int(data.get("selected_traffic_limit_gb"))
    if not trusted_legacy and flow != "key_addons":
        _validate_choices(tariff, devices, traffic)
    now_ms = int(datetime.now(UTC).timestamp() * 1000)

    key = None
    if flow == "key_renewal":
        key = await get_key_for_checkout(session, user_id, client_id=data.get("client_id"), email=data.get("email"))
        if not key or key.is_frozen:
            raise ValidationError("Подписка не найдена")
        await resolve_key_renewal_scope(session, key, tariff)
        quote = await compute_renewal_quote(
            session,
            billing_user_id=user_id,
            key_email=key.email,
            current_tariff_id=key.tariff_id,
            current_selected_device=key.selected_device_limit,
            current_selected_traffic=key.selected_traffic_limit,
            current_device_limit=getattr(key, "current_device_limit", None),
            current_traffic_limit=getattr(key, "current_traffic_limit", None),
            current_expiry_ms=normalize_expiry_ms(key.expiry_time),
            now_ms=now_ms,
            new_tariff_id=int(tariff_id),
            new_selected_device=devices,
            new_selected_traffic=traffic,
            coupon_code=data.get("applied_coupon_code"),
        )
        if (
            enforce_renewal_window
            and not quote.is_switch
            and not is_renewal_available(normalize_expiry_ms(key.expiry_time), now_ms=now_ms)
        ):
            raise ValidationError(RENEWAL_NOT_YET_AVAILABLE)
        data.update(
            email=key.email,
            client_id=key.client_id,
            server_id=key.server_id,
            cost=int(quote.net_cost_rub),
            cashback_withheld_rub=int(getattr(quote, "cashback_withheld_rub", 0)),
            selected_price_rub=int(quote.new_full_price_rub),
            new_expiry_time=int(quote.new_expiry_ms),
            total_gb=int(quote.total_gb),
            selected_device_limit=quote.selected_device_limit,
            selected_traffic_limit=quote.selected_traffic_limit,
            selected_traffic_limit_gb=quote.selected_traffic_limit,
            selected_traffic_gb=quote.selected_traffic_limit,
            coupon_id=quote.coupon_id,
            renewal_is_switch=quote.is_switch,
            cashback_operation=quote.cashback_operation,
            renewal_duration_days=legacy_duration if legacy_duration is not None else quote.duration_days,
        )
    elif flow == "key_addons":
        key = await get_key_for_checkout(session, user_id, client_id=data.get("client_id"), email=data.get("email"))
        if not key or key.is_frozen or int(key.tariff_id or 0) != int(tariff_id):
            raise ValidationError("Подписка не найдена")
        if web_addons and (
            data.get("addons_key_snapshot") != checkout_key_snapshot(key)
            or normalize_expiry_ms(key.expiry_time) <= now_ms
        ):
            raise ValidationError("Подписка изменилась. Повторите расчёт дополнений.")
        await _freeze_addons(session, data, key, tariff, devices, traffic, now_ms, trusted_legacy=trusted_legacy)
        if web_addons and (
            data.get("final_price_rub") != data["cost"]
            or data.get("total_price_rub") != data["total_price"]
            or data.get("addons_mode") != data["pack_mode"]
            or data.get("new_device_limit") != data["target_device_limit"]
            or data.get("new_traffic_gb") != data["target_traffic_limit"]
        ):
            raise ValidationError("Условия заказа изменились. Повторите расчёт дополнений.")
    else:
        await validate_trial_checkout(session, user_id, tariff, flow, enforce_availability=enforce_trial_availability)
        if not trusted_legacy and not await is_tariff_visible_for(session, user_id, tariff):
            raise ValidationError("Тариф недоступен")
        if flow == "gift_create" and tariff.get("group_code") != "gifts":
            raise ValidationError("Тариф подарка не найден")
        if flow != "gift_create" and tariff.get("group_code") == "gifts":
            raise ValidationError("Для подарка требуется отдельное оформление")
        if (
            not trusted_legacy
            and await get_tariff_cooldown_remaining(
                session, user_id, int(tariff_id), int(tariff.get("cooldown_days") or 0)
            )
            > 0
        ):
            raise ValidationError("Тариф временно недоступен для повторной покупки")
        duration = legacy_duration if legacy_duration is not None else int(tariff.get("duration_days") or 0)
        if flow == "trial_purchase" and legacy_duration is None and await get_trial(session, user_id) == -1:
            duration += max(0, int(NOTIFICATIONS_CONFIG.get("EXTRA_DAYS_AFTER_EXPIRY", NOTIFY_EXTRA_DAYS)))
        if duration <= 0:
            raise ValidationError("Некорректная длительность тарифа")
        price = int(calculate_config_price(tariff, devices, traffic))
        price, _, coupon_id, _ = await resolve_percent_coupon_soft(
            session=session,
            billing_user_id=user_id,
            base_price_rub=price,
            tariff_id=int(tariff_id),
            coupon_code=data.get("applied_coupon_code"),
        )
        data.update(
            cost=int(price),
            selected_price_rub=int(price),
            coupon_id=coupon_id,
            new_expiry_time=now_ms + duration * 86400000,
            selected_duration_days=duration,
        )
        if flow != "gift_create":
            from handlers.utils import generate_random_email

            operation_id = uuid.uuid4()
            data["created_client_id"] = str(operation_id)
            data["created_email"] = await generate_random_email(session=session)
            data["created_cluster"] = (
                await select_cluster(session, tariff_id=tariff_id, is_trial=flow == "trial_purchase")
            ).cluster_name
    if legacy_cost is not None and legacy_cost >= 0:
        if flow == "key_renewal" and legacy_cost != data["cost"]:
            data["cashback_withheld_rub"] = 0
        data["cost"] = legacy_cost
        data["selected_price_rub"] = legacy_cost
    for field, value in legacy_terms.items():
        data[field] = _optional_int(value)
    if legacy_expiry is not None and legacy_expiry > 0:
        data["new_expiry_time"] = normalize_expiry_ms(legacy_expiry)
    if not trusted_legacy and flow in {"tariff_purchase", "key_renewal"}:
        terms = await preview_checkout_autopay_terms(
            session, user_id, data, provider_id=str(meta.get("autopay_provider") or "YOOKASSA_AUTOPAY")
        )
        if terms:
            data["autopay_amount"] = terms["amount"]
            data["autopay_period_days"] = terms["period_days"]
    cost = int(data.get("cost") or 0)
    if web_gift and gift_order_metadata(meta) != gift_order_metadata(data):
        raise ValidationError("Условия покупки подарка изменились. Повторите расчёт.")
    if web_trial and trial_order_metadata(meta) != trial_order_metadata(data):
        raise ValidationError("Условия пробного периода изменились. Повторите расчёт.")
    balance = await get_checkout_balance(session, user_id) if bound else await get_balance(session, user_id)
    shortfall = max(0, ceil(cost - float(balance or 0)))
    if not trusted_legacy and float(amount) < shortfall:
        raise InsufficientFundsError("Сумма платежа недостаточна для выбранной операции")
    result = {"state": state, "data": data}
    if key is not None:
        result["key_snapshot"] = checkout_key_snapshot(key)
    if temp and not snapshot:
        result["temporary_checkout"] = copy.deepcopy(temp)
    return result


async def normalize_legacy_checkout_intent(
    session: AsyncSession, user_id: int, saved_metadata: dict, amount: float
) -> dict:
    """Приводит сохранённые условия прежней оплаты к текущему формату."""
    metadata = copy.deepcopy(saved_metadata or {})
    old_flow = str(metadata.get("flow_type") or "").lower()
    if (
        not old_flow
        and metadata.get("fast_flow") in {True, "true"}
        and all(
            metadata.get(field) not in (None, "", "None", "null")
            for field in ("client_id", "tariff_id", "new_expiry_time", "cost")
        )
    ):
        old_flow = "renewal"
    flow = metadata.get("payment_flow") or {
        "renewal": "key_renewal",
        "purchase": "tariff_purchase",
        "addons": "key_addons",
        "gift": "gift_create",
        "gift_create": "gift_create",
    }.get(old_flow, "balance_topup")
    metadata["payment_flow"] = flow
    for field in (
        "tariff_id",
        "cost",
        "selected_price_rub",
        "selected_duration_days",
        "new_expiry_time",
        "selected_device_limit",
        "selected_traffic_limit",
        "selected_traffic_gb",
        "coupon_id",
    ):
        if metadata.get(field) in {"None", "null", ""}:
            metadata[field] = None
    if flow == "key_addons" and metadata.get("cost") is None:
        metadata["cost"] = metadata.get("agreed_extra_price", metadata.get("extra_price"))
    return await freeze_checkout_intent(
        session,
        UserId(user_id),
        metadata,
        amount,
        trusted_legacy=True,
        enforce_renewal_window=False,
        enforce_trial_availability=False,
    )


async def _freeze_addons(session, data, key, tariff, devices, traffic, now_ms, *, trusted_legacy=False):
    web_addons = "addons_operation_id" in data
    pack_flags = get_pack_flags()
    pack_devices, pack_traffic, pack_mode = pack_flags
    cur_devices = key.current_device_limit if key.current_device_limit is not None else key.selected_device_limit
    cur_traffic = resolve_key_traffic_limit_gb(checkout_key_snapshot(key), tariff)
    if web_addons and cur_devices is None:
        cur_devices = tariff.get("device_limit")
    if trusted_legacy:
        cfg = normalize_tariff_config(tariff)
        has_device = bool(cfg.get("device_options")) and (not pack_mode or pack_devices)
        has_traffic = bool(
            cfg.get("traffic_options_gb") or (pack_mode and tariff.get("traffic_addon_options_gb"))
        ) and (not pack_mode or pack_traffic)
    else:
        if not tariff.get("configurable"):
            raise ValidationError("Тариф не поддерживает изменение конфигурации")
        active_devices = cur_devices if cur_devices is not None else tariff.get("device_limit")
        cfg = addon_tariff_config(
            tariff,
            pack_mode=bool(pack_mode),
            current_devices=active_devices,
            current_traffic=cur_traffic,
            pack_flags=pack_flags,
        )
        try:
            ensure_allowed_config(
                cfg,
                devices if pack_mode or devices != active_devices else None,
                traffic if pack_mode or traffic != cur_traffic else None,
                exact_options=True,
            )
        except ConfigOptionRejected as exc:
            raise ValidationError(str(exc)) from exc
        keep_existing_devices = not pack_mode and devices is not None and devices == cur_devices
        has_device = bool(cfg["device_options"]) or (keep_existing_devices and devices != tariff.get("device_limit"))
        has_traffic = bool(cfg["traffic_options_gb"])
    if web_addons:
        has_device = has_device and data.get("include_device") is True and devices is not None
        has_traffic = has_traffic and data.get("include_traffic") is True and traffic is not None
    base = int(calculate_config_price(tariff, cur_devices, cur_traffic))
    if pack_mode:
        extra = calc_pack_full_price_rub(tariff, has_device, has_traffic, devices, traffic)
        total = base + extra
        if MODES_CONFIG.get("KEY_ADDONS_RECALC_PRICE", TARIFFS_CONFIG.get("KEY_ADDONS_RECALC_PRICE", False)):
            duration_ms = max(1, int(tariff.get("duration_days") or 30) * 86400000)
            remaining_ms = min(duration_ms, max(0, normalize_expiry_ms(key.expiry_time) - now_ms))
            if web_addons:
                duration = max(1, duration_ms // 1000)
                extra = (extra * (remaining_ms // 1000) + duration - 1) // duration
            else:
                extra = ceil(extra * remaining_ms / duration_ms)
        effective_devices, traffic_bytes = await get_effective_limits_for_key(
            session,
            int(tariff["id"]),
            cur_devices,
            cur_traffic,
            tariff=tariff,
        )
        effective_traffic = int(traffic_bytes / GB) if traffic_bytes else 0
        if has_device and devices is not None:
            if web_addons and cur_devices is None:
                effective_devices = devices
            else:
                effective_devices = 0 if devices <= 0 or not effective_devices else int(effective_devices) + devices
        if has_traffic and traffic is not None:
            if web_addons and cur_traffic is None:
                effective_traffic = traffic
            else:
                effective_traffic = 0 if traffic <= 0 or effective_traffic <= 0 else effective_traffic + traffic
    else:
        target_devices = devices if has_device else (cur_devices if web_addons else None)
        target_traffic = traffic if has_traffic and traffic is not None else cur_traffic
        total = int(calculate_config_price(tariff, target_devices, target_traffic))
        extra = max(0, total - base)
        effective_devices, traffic_bytes = await get_effective_limits_for_key(
            session,
            int(tariff["id"]),
            target_devices,
            target_traffic,
            tariff=tariff,
        )
        effective_traffic = int(traffic_bytes / GB) if traffic_bytes else 0
    extra, _, coupon_id, _ = await resolve_percent_coupon_soft(
        session=session,
        billing_user_id=UserId(key.user_id),
        base_price_rub=extra,
        coupon_code=data.get("applied_coupon_code"),
    )
    data.update(
        cost=int(extra),
        coupon_id=coupon_id,
        client_id=key.client_id,
        email=key.email,
        agreed_extra_price=int(extra),
        original_price=base,
        current_device_limit=cur_devices,
        current_traffic_gb=cur_traffic,
        server_id=key.server_id,
        new_expiry_time=normalize_expiry_ms(key.expiry_time),
        target_device_limit=int(effective_devices or 0),
        target_traffic_limit=int(effective_traffic),
        total_price=int(total),
        pack_mode=pack_mode,
        has_device_choice=has_device,
        has_traffic_choice=has_traffic and data.get("include_traffic") is not False,
    )


async def apply_checkout_intent(
    session: AsyncSession,
    user_id: int,
    intent: dict,
    paid_amount: float,
    *,
    result_sink: dict | None = None,
) -> str | None:
    """Выполняет сохранённую оплаченную операцию клиента."""
    user_id = UserId(user_id)
    data = intent.get("data") or {}
    state = intent.get("state")
    if state == "balance_topup" or not state:
        return None
    web_trial = "trial_operation_id" in data
    if web_trial and (
        state != "waiting_for_payment"
        or data.get("payment_flow") != "trial_purchase"
        or data.get("required_amount") != paid_amount
    ):
        raise ValidationError("Счёт не соответствует пробному периоду")
    if "gift_create_operation_id" in data:
        if state not in {"waiting_for_gift_payment", "waiting_for_payment"}:
            raise ValidationError("Некорректный вид операции для покупки подарка")
        receipt = await apply_paid_gift(session, user_id, data, paid_amount)
        if result_sink is not None:
            result_sink["gift"] = {"gift_id": receipt.gift_id, **receipt.details}
        return None
    if state == "waiting_for_addons_payment" and "addons_operation_id" in data:
        return await apply_paid_addons(session, user_id, intent, paid_amount)
    cost = int(data.get("cost") or 0)
    if not web_trial and float(await get_balance(session, user_id)) < cost:
        raise InsufficientFundsError("Средства для завершения оплаченной операции недоступны")
    flow = data.get("payment_flow")
    client_id = None
    if state == "waiting_for_renewal_payment":
        key = await get_key_by_server(session, user_id, str(data.get("client_id") or ""))
        if not key:
            raise ValidationError("Подписка не найдена у владельца платежа")
        new_expiry = int(data["new_expiry_time"])
        if data.get("renewal_is_switch") is not True:
            new_expiry = max(new_expiry, normalize_expiry_ms(key.expiry_time))
        result = await execute_renewal(
            session=session,
            billing_user_id=user_id,
            client_id=key.client_id,
            key_email=key.email,
            key_server_id=key.server_id,
            tariff_id=int(data["tariff_id"]),
            new_expiry_time=new_expiry,
            total_gb=int(data.get("total_gb") or 0),
            cost=cost,
            cashback_withheld_rub=int(data.get("cashback_withheld_rub") or 0),
            selected_device_limit=_optional_int(data.get("selected_device_limit")),
            selected_traffic_limit=_optional_int(data.get("selected_traffic_limit")),
            selected_price_rub=int(data.get("selected_price_rub") or cost),
            coupon_id=_optional_int(data.get("coupon_id")),
            coupon_paid_quote=True,
            expected_expiry_time=normalize_expiry_ms(key.expiry_time),
            expected_key_snapshot=intent.get("key_snapshot") or checkout_key_snapshot(key),
            renewal_duration_days=_optional_int(
                data.get("renewal_duration_days") or data.get("selected_duration_days")
            ),
        )
        client_id = result.client_id
    elif state == "waiting_for_addons_payment":
        client_id = await _apply_addons(session, user_id, data)
    elif state == "waiting_for_gift_payment" or flow == "gift_create":
        gift = await create_gift(
            session,
            sender_user_ref=user_id,
            tariff_id=int(data["tariff_id"]),
            selected_device_limit=_optional_int(data.get("selected_device_limit")),
            selected_traffic_gb=_optional_int(data.get("selected_traffic_limit_gb")),
            selected_price_rub=cost,
        )
        if result_sink is not None:
            result_sink["gift"] = {
                "gift_id": gift.gift_id,
                "gift_link": gift.gift_link,
                "site_gift_link": gift.site_gift_link,
                "tariff_name": gift.tariff_name,
                "duration_text": gift.duration_text,
                "expiry_time": gift.expiry_time.isoformat(),
                "cashback_rub": gift.cashback_rub,
                "pending_cashback_rub": gift.pending_cashback_rub,
                "gift_rule": gift.gift_rule,
            }
    elif state == "waiting_for_payment":
        result = await create_vpn_key_headless(
            session,
            tg_id=user_id,
            expiry_time=datetime.fromtimestamp(int(data["new_expiry_time"]) / 1000, tz=UTC),
            plan=int(data["tariff_id"]),
            selected_device_limit=_optional_int(data.get("selected_device_limit")),
            selected_traffic_gb=_optional_int(data.get("selected_traffic_limit_gb")),
            selected_price_rub=cost,
            forced_cluster=data["created_cluster"],
            forced_client_id=data["created_client_id"],
            forced_email=data["created_email"],
            is_trial=flow == "trial_purchase",
            **({"trial_order": data} if web_trial else {}),
        )
        client_id = result.client_id
    else:
        raise ValidationError("Неизвестная оплаченная операция")
    coupon_id = _optional_int(data.get("coupon_id"))
    if coupon_id is not None and state != "waiting_for_renewal_payment":
        await mark_coupon_used(session, coupon_id, user_id)
    previous = intent.get("temporary_checkout")
    if previous and await get_temporary_data(session, user_id) == previous:
        await clear_temporary_data(session, user_id)
    return client_id


async def apply_paid_addons(session: AsyncSession, user_id: UserId, intent: dict, amount: float) -> str:
    """Применяет оплаченную веб-докупку по согласованному снимку подписки."""
    async with session.begin_nested():
        receipt = await prepare_addons_receipt(session, user_id, amount, intent)
        if receipt.balance_rub is not None:
            return receipt.client_id
        data = intent["data"]
        key = await get_key_for_checkout(session, user_id, client_id=receipt.client_id, email=data["email"])
        if (
            key is None
            or key.is_frozen
            or checkout_key_snapshot(key) != intent["key_snapshot"]
            or normalize_expiry_ms(key.expiry_time) <= int(datetime.now(UTC).timestamp() * 1000)
        ):
            raise ValidationError("Подписка изменилась после создания счёта")
        devices = data.get("include_device") is True and data.get("selected_device_limit") is not None
        traffic = data.get("include_traffic") is True and data.get("selected_traffic_gb") is not None
        if not (devices or traffic):
            raise ValidationError("Не выбраны дополнения для подписки")
        coupon_id = _optional_int(data.get("coupon_id"))
        if coupon_id is not None and await check_coupon_usage(session, coupon_id, user_id):
            raise ValidationError("Купон уже использован")
        await _apply_addons(
            session,
            user_id,
            {
                **data,
                "cost": receipt.charged_rub,
                "total_price": data["total_price_rub"],
                "pack_mode": data["addons_mode"],
                "target_device_limit": receipt.new_device_limit,
                "target_traffic_limit": receipt.new_traffic_gb,
                "new_expiry_time": normalize_expiry_ms(key.expiry_time),
                "has_device_choice": devices,
                "has_traffic_choice": traffic,
                "selected_traffic_limit_gb": data.get("selected_traffic_gb"),
            },
            locked_key=key,
        )
        if coupon_id is not None:
            await mark_coupon_used(session, coupon_id, user_id)
        await record_subscription_event(
            session,
            event_type="addons",
            user_id=user_id,
            client_id=receipt.client_id,
            tariff_id=receipt.tariff_id,
            server_id=key.server_id,
            price_rub=receipt.charged_rub,
            expiry_time=key.expiry_time,
            source=client_origin(),
        )
        receipt.balance_rub = await get_checkout_balance(session, user_id)
        session.add(receipt)
        await session.flush()
        return receipt.client_id


async def _apply_addons(session, user_id, data, *, locked_key=None):
    key = locked_key or await get_key_by_user_and_email(session, UserId(user_id), data["email"])
    if not key or key.client_id != data["client_id"]:
        raise ValidationError("Подписка не найдена у владельца платежа")
    tariff = await get_tariff_by_id(session, int(data["tariff_id"]))
    if not tariff:
        raise ValidationError("Тариф не найден")
    traffic_changed = (
        bool(data.get("has_traffic_choice")) and _optional_int(data.get("selected_traffic_limit_gb")) is not None
    )
    traffic_limit_gb = int(data["target_traffic_limit"])
    if data.get("include_traffic") is False:
        traffic_limit_gb = int(resolve_key_traffic_limit_gb(checkout_key_snapshot(key), tariff) or 0)
    elif not traffic_changed and traffic_limit_gb == 0:
        preserved_traffic = data.get("current_traffic_gb")
        if preserved_traffic is None:
            preserved_traffic = resolve_key_traffic_limit_gb(checkout_key_snapshot(key), tariff)
        traffic_limit_gb = int(preserved_traffic or 0)
    if locked_key is not None:
        devices = key.current_device_limit if key.current_device_limit is not None else key.selected_device_limit
        if devices is None:
            devices = tariff.get("device_limit")
        if traffic_limit_gb != data["target_traffic_limit"] or (
            not data["has_device_choice"] and int(devices or 0) != data["target_device_limit"]
        ):
            raise ValidationError("Лимиты подписки изменились после создания счёта")
        if await update_balance(session, user_id, -int(data["cost"])) is None:
            raise InsufficientFundsError("Недостаточно средств для дополнений")
    succeeded = await renew_key_in_cluster(
        cluster_id=key.server_id,
        email=key.email,
        client_id=key.client_id,
        new_expiry_time=max(int(data["new_expiry_time"]), normalize_expiry_ms(key.expiry_time)),
        total_gb=traffic_limit_gb,
        session=session,
        hwid_device_limit=int(data["target_device_limit"]),
        reset_traffic=False,
        addons_only=True,
        target_subgroup=tariff.get("subgroup_title"),
        old_subgroup=tariff.get("subgroup_title"),
        plan=int(data["tariff_id"]),
    )
    if not succeeded:
        raise ValidationError("Не удалось применить оплаченные дополнения")
    if locked_key is None and await update_balance(session, user_id, -int(data["cost"])) is None:
        raise InsufficientFundsError("Недостаточно средств для дополнений")
    await save_key_config_with_mode(
        session=session,
        email=key.email,
        selected_devices=int(data["target_device_limit"])
        if data.get("pack_mode")
        else _optional_int(data.get("selected_device_limit")),
        selected_traffic_gb=traffic_limit_gb
        if data.get("pack_mode")
        else _optional_int(data.get("selected_traffic_limit_gb")),
        total_price=int(data["total_price"]),
        has_device_choice=bool(data["has_device_choice"]),
        has_traffic_choice=bool(data["has_traffic_choice"]) and data.get("include_traffic") is not False,
        config_mode="pack" if data.get("pack_mode") else "addon",
        user_id=user_id if locked_key is not None else None,
        preserve_devices=locked_key is not None and not data["has_device_choice"],
    )
    await record_paid_purchase(session, user_id, int(data["cost"]), "key_addons", key.client_id)
    return key.client_id
