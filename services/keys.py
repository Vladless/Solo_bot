from __future__ import annotations

import uuid

from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from math import ceil
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from core.settings.tariffs_config import normalize_tariff_config
from database import (
    get_balance,
    get_key_details,
    get_tariff_by_id,
    reset_key_current_limits_to_selected,
    save_key_config_with_mode,
    update_balance,
    update_key_expiry,
    update_trial,
)
from database.access.resolution import TelegramId, UserId, resolve_user_optional
from database.keys import (
    get_key_by_client_id,
    get_key_by_user_and_email,
    lock_owned_key_for_operation,
    resolve_key_operation_owner,
    update_key_post_creation_snapshot,
    update_key_renewal_snapshot,
)
from database.models import RenewalReceipt
from database.servers import cluster_name_exists, get_cluster_name_for_server_name
from database.users import get_checkout_balance, get_trial
from logger import logger
from services.payments import record_paid_purchase
from services.payments.cashback_basis import refund_cashback
from services.payments.purchase_receipt import prepare_purchase_receipt
from services.payments.renewal_receipt import renewal_invoice
from services.renewal_access import resolve_key_renewal_scope, resolve_key_renewal_tariff
from settings.texts import RENEWAL_CURRENT_TARIFF_UNAVAILABLE, RENEWAL_FROZEN_UNAVAILABLE

from .errors import InsufficientFundsError, NotFoundError, ServiceError, ValidationError


if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


@dataclass
class RenewalPricing:
    """Расчёт цены продления (без фактического продления)."""

    base_price_rub: int
    discount_rub: int
    final_price_rub: int
    coupon_id: int | None
    applied_coupon_code: str | None
    total_gb: int
    balance: float
    required_amount: int
    payment_required: bool
    duration_days: int
    selected_device_limit: int | None
    selected_traffic_limit: int | None
    carried_addons_rub: int = 0
    carried_device_limit: int | None = None
    carried_traffic_limit: int | None = None
    last_tariff_change_at: datetime | None = None
    current_tariff: dict[str, Any] | None = None
    current_key_snapshot: dict[str, Any] | None = None
    cashback_basis: list | None = None


@dataclass
class RenewalQuote:
    """Расчёт стоимости и срока продления или смены тарифа."""

    is_switch: bool
    duration_days: int
    selected_device_limit: int | None
    selected_traffic_limit: int | None
    total_gb: int
    new_full_price_rub: int
    credit_rub: int
    net_cost_rub: int
    refund_to_balance_rub: int
    new_expiry_ms: int
    coupon_id: int | None = None
    applied_coupon_code: str | None = None
    cashback_withheld_rub: int = 0
    credit_days: int = 0
    credit_value_rub: int = 0
    keeps_period: bool = False
    carried_addons_rub: int = 0
    carried_device_limit: int | None = None
    carried_traffic_limit: int | None = None
    cashback_operation: str = "key_renewal"


@dataclass
class RenewalResult:
    """Результат фактического продления."""

    ok: bool
    client_id: str
    tariff_id: int
    charged_rub: int
    balance_rub: float
    new_expiry_time: int
    base_price_rub: int = 0
    discount_rub: int = 0
    final_price_rub: int = 0
    applied_coupon_code: str | None = None


async def resolve_cluster_name(session: AsyncSession, server_or_cluster: str) -> str | None:
    """Определяет имя кластера по кластеру или серверу."""
    if await cluster_name_exists(session, server_or_cluster):
        return server_or_cluster
    return await get_cluster_name_for_server_name(session, server_or_cluster)


def normalize_expiry_ms(raw_value: int | float | None) -> int:
    """Приводит срок истечения к миллисекундам."""
    if not raw_value:
        return 0
    value = int(raw_value)
    if value > 10**13:
        value //= 1000
    elif value < 10**10:
        value *= 1000
    return value


def _resolve_effective_limits(
    tariff: dict[str, Any],
    selected_device_limit: int | None,
    selected_traffic_limit: int | None,
) -> tuple[int | None, int | None]:
    """Определяет финальные device/traffic лимиты по тарифу и выбору пользователя."""
    new_tariff_device = tariff.get("device_limit")
    new_tariff_traffic = tariff.get("traffic_limit")

    if new_tariff_device is None:
        final_device = None
    elif selected_device_limit is not None:
        final_device = int(selected_device_limit)
    else:
        final_device = new_tariff_device

    if new_tariff_traffic is None:
        final_traffic = None
    elif selected_traffic_limit is not None:
        final_traffic = int(selected_traffic_limit)
    else:
        final_traffic = int(new_tariff_traffic)

    return final_device, final_traffic


async def calculate_renewal_pricing(
    session: AsyncSession,
    billing_user_id: int,
    key_email: str,
    tariff_id: int,
    coupon_code: str | None = None,
    selected_device_limit: int | None = None,
    selected_traffic_limit: int | None = None,
    credit_rub: float = 0.0,
    *,
    cleanup_invalid_hold: bool = True,
) -> RenewalPricing:
    """Рассчитывает стоимость продления по выбранным лимитам."""
    from services.coupons import resolve_percent_coupon

    owner_ref = billing_user_id if isinstance(billing_user_id, TelegramId) else UserId(billing_user_id)
    owner = await resolve_user_optional(session, owner_ref)
    if owner is None:
        raise NotFoundError("Пользователь не найден")
    billing_user_id = UserId(owner.id)

    tariff = await get_tariff_by_id(session, int(tariff_id))
    if not tariff or not tariff.get("is_active", True):
        raise NotFoundError("Тариф не найден")

    duration_days = int(tariff.get("duration_days") or 0)
    if duration_days <= 0:
        raise ValidationError("Некорректная длительность тарифа")

    key_details = await get_key_details(session, key_email)
    current_key = await get_key_by_user_and_email(session, owner.id, key_email)
    if (
        current_key is None
        or not key_details
        or key_details.get("user_id") != owner.id
        or key_details.get("client_id") != current_key.client_id
    ):
        raise NotFoundError("Подписка не найдена")

    is_configurable = bool(tariff.get("configurable"))
    key_details = {**key_details, **renewal_key_snapshot(current_key)}
    current_tariff_id = current_key.tariff_id
    same_tariff = current_tariff_id is not None and int(current_tariff_id) == int(tariff_id)
    current_tariff = tariff if same_tariff else await resolve_key_renewal_tariff(session, current_key)

    if is_configurable and (selected_device_limit is not None or selected_traffic_limit is not None):
        device_options_raw = tariff.get("device_options") or []
        traffic_options_raw = tariff.get("traffic_options_gb") or []
        device_options = {int(v) for v in device_options_raw if str(v).lstrip("-").isdigit()}
        traffic_options = {int(v) for v in traffic_options_raw if str(v).lstrip("-").isdigit()}

        if selected_device_limit is not None:
            if device_options and int(selected_device_limit) not in device_options:
                raise ValidationError(f"Недопустимое количество устройств. Доступно: {sorted(device_options)}")
            sel_dev_int = int(selected_device_limit)
        else:
            existing = key_details.get("selected_device_limit") if same_tariff else None
            sel_dev_int = int(existing) if existing is not None else None

        if selected_traffic_limit is not None:
            if tariff.get("traffic_addon_options_gb") is not None:
                from services.tariffs import ConfigOptionRejected, ensure_allowed_config

                try:
                    ensure_allowed_config(tariff, selected_traffic_gb=selected_traffic_limit)
                except ConfigOptionRejected as exc:
                    raise ValidationError(str(exc)) from exc
            elif traffic_options and int(selected_traffic_limit) not in traffic_options:
                raise ValidationError(f"Недопустимый объём трафика. Доступно (ГБ): {sorted(traffic_options)}")
            sel_trf_int = int(selected_traffic_limit)
        else:
            existing = key_details.get("selected_traffic_limit") if same_tariff else None
            sel_trf_int = int(existing) if existing is not None else None
    elif same_tariff:
        selected_device = key_details.get("selected_device_limit")
        selected_traffic = key_details.get("selected_traffic_limit")
        sel_dev_int = int(selected_device) if selected_device is not None else None
        sel_trf_int = int(selected_traffic) if selected_traffic is not None else None
    else:
        sel_dev_int = None
        sel_trf_int = None

    from services.tariffs import (
        calculate_config_price as calc_price_buy,
        resolve_config_base_limits,
    )
    from services.tariffs.renewal_groups import is_same_renewal_family

    if is_configurable:
        base_device, base_traffic = (
            _resolve_effective_limits(tariff, None, None)
            if same_tariff or is_same_renewal_family(current_tariff, tariff)
            else resolve_config_base_limits(tariff)
        )
        if sel_dev_int is None:
            sel_dev_int = base_device
        if sel_trf_int is None:
            sel_trf_int = base_traffic
        if current_tariff is None:
            if selected_device_limit is None:
                saved = current_key.current_device_limit
                if saved is None:
                    saved = current_key.selected_device_limit
                if saved is not None and int(saved) in (tariff.get("device_options") or []):
                    sel_dev_int = int(saved)
            if selected_traffic_limit is None:
                saved = current_key.current_traffic_limit
                if saved is None:
                    saved = current_key.selected_traffic_limit
                if saved is not None and int(saved) in (tariff.get("traffic_options_gb") or []):
                    sel_trf_int = int(saved)

    total_price_rub = int(
        calc_price_buy(
            tariff=tariff,
            selected_device_limit=sel_dev_int,
            selected_traffic_gb=sel_trf_int,
        )
    )
    if total_price_rub <= 0:
        raise ValidationError("Некорректная стоимость продления")

    from services.addons import resolve_carried_addons

    carried = resolve_carried_addons(
        tariff, key_details, sel_dev_int, sel_trf_int, current_tariff=current_tariff or tariff
    )
    total_price_rub += carried.price_rub

    final_price_rub, discount_rub, coupon_id, applied_code = await resolve_percent_coupon(
        session=session,
        billing_user_id=billing_user_id,
        base_price_rub=total_price_rub,
        tariff_id=int(tariff_id),
        coupon_code=coupon_code,
        cleanup_invalid_hold=cleanup_invalid_hold,
    )

    if credit_rub and credit_rub > 0:
        final_price_rub = int(max(0, round(float(final_price_rub) - float(credit_rub))))

    from services.tariffs.tariff_display import GB, get_effective_limits_for_key

    _, traffic_bytes = await get_effective_limits_for_key(
        session=session,
        tariff_id=int(tariff_id),
        selected_device_limit=sel_dev_int,
        selected_traffic_gb=sel_trf_int,
    )
    total_gb = int(traffic_bytes / GB) if traffic_bytes else 0

    balance = await get_checkout_balance(session, billing_user_id)
    if balance is None:
        raise NotFoundError("Пользователь не найден")
    required = max(0, ceil(final_price_rub - balance))

    return RenewalPricing(
        base_price_rub=total_price_rub,
        discount_rub=discount_rub,
        final_price_rub=final_price_rub,
        coupon_id=coupon_id,
        applied_coupon_code=applied_code,
        total_gb=total_gb,
        balance=balance,
        required_amount=required,
        payment_required=required > 0,
        duration_days=duration_days,
        selected_device_limit=sel_dev_int,
        selected_traffic_limit=sel_trf_int,
        carried_addons_rub=carried.price_rub,
        carried_device_limit=carried.device_limit,
        carried_traffic_limit=carried.traffic_gb,
        last_tariff_change_at=getattr(current_key, "last_tariff_change_at", None),
        current_tariff=current_tariff,
        current_key_snapshot=renewal_key_snapshot(current_key),
        cashback_basis=getattr(current_key, "cashback_basis", None),
    )


_DAY_MS = 86_400_000


async def compute_remaining_credit(
    session: AsyncSession,
    *,
    now_ms: int,
    current_expiry_ms: int,
    current_tariff_id: int | None,
    current_selected_device: int | None,
    current_selected_traffic: int | None,
    current_device_limit: int | None = None,
    current_traffic_limit: int | None = None,
    current_tariff: dict | None = None,
    cashback_basis: list | None = None,
) -> float:
    """Стоимость остатка текущей конфигурации в рублях."""
    if current_tariff_id is None and current_tariff is None:
        return 0.0
    remaining_ms = max(0, int(current_expiry_ms) - int(now_ms))
    if remaining_ms <= 0:
        return 0.0
    from services.payments.cashback_basis import unused_payment

    paid, legacy_ms = unused_payment(cashback_basis, remaining_ms)
    if not legacy_ms:
        return round(float(paid), 2)
    old_tariff = current_tariff or await get_tariff_by_id(session, int(current_tariff_id))
    if not old_tariff:
        return round(float(paid), 2)
    old_duration = int(old_tariff.get("duration_days") or 0)
    if old_duration <= 0:
        return round(float(paid), 2)
    from services.tariffs import calculate_config_price

    old_price = float(
        calculate_config_price(
            tariff=old_tariff,
            selected_device_limit=int(current_selected_device) if current_selected_device is not None else None,
            selected_traffic_gb=int(current_selected_traffic) if current_selected_traffic is not None else None,
        )
    )
    from services.addons import calc_carried_addons_price_rub

    base_devices = (
        int(current_selected_device)
        if current_selected_device is not None
        else int(old_tariff.get("device_limit") or 0)
    )
    base_traffic = (
        int(current_selected_traffic)
        if current_selected_traffic is not None
        else int(old_tariff.get("traffic_limit") or 0)
    )
    old_price += calc_carried_addons_price_rub(
        old_tariff,
        base_devices,
        base_traffic,
        current_device_limit,
        current_traffic_limit,
        include_disabled=True,
    )
    return round(float(paid) + legacy_ms / _DAY_MS * (old_price / old_duration), 2)


async def _is_trial_tariff(session: AsyncSession, tariff_id: int | None) -> bool:
    """Триал ли текущий тариф."""
    if not tariff_id:
        return False
    tariff = await get_tariff_by_id(session, int(tariff_id))
    return bool(tariff) and (tariff.get("group_code") or "").strip() == "trial"


async def _is_same_config(
    session: AsyncSession,
    *,
    current_tariff_id: int | None,
    current_selected_device: int | None,
    current_selected_traffic: int | None,
    new_tariff_id: int,
    new_selected_device: int | None,
    new_selected_traffic: int | None,
    current_tariff: dict | None = None,
    current_device_limit: int | None = None,
    current_traffic_limit: int | None = None,
    carry_addons: bool = True,
) -> bool:
    """Сравнивает группу, подгруппу и базовые лимиты тарифа."""
    old_tariff = current_tariff
    if old_tariff is None and current_tariff_id is not None:
        old_tariff = await get_tariff_by_id(session, int(current_tariff_id))
    new_tariff = (
        old_tariff
        if old_tariff is not None and int(old_tariff.get("id") or 0) == int(new_tariff_id)
        else await get_tariff_by_id(session, int(new_tariff_id))
    )
    from services.tariffs.renewal_groups import is_same_renewal_family

    if not new_tariff:
        return False
    if bool((old_tariff or {}).get("monthly_traffic_reset")) != bool(new_tariff.get("monthly_traffic_reset")):
        return False
    if old_tariff is not None and not is_same_renewal_family(old_tariff, new_tariff):
        return False

    from services.tariffs.tariff_display import get_effective_limits_for_key

    new_dev, new_trf = await get_effective_limits_for_key(
        session,
        tariff_id=int(new_tariff_id),
        selected_device_limit=new_selected_device,
        selected_traffic_gb=new_selected_traffic,
        tariff=new_tariff,
    )
    if old_tariff is None:
        old_dev = current_device_limit if current_device_limit is not None else current_selected_device
        old_trf_gb = current_traffic_limit if current_traffic_limit is not None else current_selected_traffic
        if old_dev is None or old_trf_gb is None:
            return False
        if carry_addons:
            from services.addons import resolve_carried_addons

            carried = resolve_carried_addons(
                new_tariff,
                {
                    "tariff_id": current_tariff_id,
                    "selected_device_limit": current_selected_device,
                    "selected_traffic_limit": current_selected_traffic,
                    "current_device_limit": current_device_limit,
                    "current_traffic_limit": current_traffic_limit,
                },
                new_selected_device,
                new_selected_traffic,
                current_tariff=new_tariff,
            )
            if carried.device_limit is not None:
                new_dev = carried.device_limit
            if carried.traffic_gb is not None:
                new_trf = carried.traffic_gb * 1024**3
        return int(old_dev) == new_dev and int(old_trf_gb) * 1024**3 == new_trf
    old_dev, old_trf = await get_effective_limits_for_key(
        session,
        tariff_id=current_tariff_id,
        selected_device_limit=current_selected_device,
        selected_traffic_gb=current_selected_traffic,
        tariff=old_tariff,
    )
    return old_dev == new_dev and old_trf == new_trf


async def compute_renewal_expiry(
    session: AsyncSession,
    *,
    now_ms: int,
    current_expiry_ms: int,
    current_tariff_id: int | None,
    current_selected_device: int | None,
    current_selected_traffic: int | None,
    new_tariff_id: int,
    new_selected_device: int | None,
    new_selected_traffic: int | None,
    new_duration_days: int | None = None,
    current_tariff: dict | None = None,
    current_device_limit: int | None = None,
    current_traffic_limit: int | None = None,
    carry_addons: bool = True,
) -> int:
    """Рассчитывает новый срок с учётом остатка и конфигурации."""
    now_ms = int(now_ms)
    current_expiry_ms = int(current_expiry_ms)
    new_tariff = await get_tariff_by_id(session, int(new_tariff_id))
    new_duration = (
        int(new_duration_days) if new_duration_days is not None else int((new_tariff or {}).get("duration_days") or 0)
    )
    new_dur_ms = new_duration * _DAY_MS
    remaining_ms = max(0, current_expiry_ms - now_ms)

    if remaining_ms <= 0:
        return now_ms + new_dur_ms

    old_tariff = current_tariff
    if old_tariff is None and current_tariff_id is not None:
        old_tariff = await get_tariff_by_id(session, int(current_tariff_id))

    same_config = await _is_same_config(
        session,
        current_tariff_id=current_tariff_id,
        current_selected_device=current_selected_device,
        current_selected_traffic=current_selected_traffic,
        new_tariff_id=new_tariff_id,
        new_selected_device=new_selected_device,
        new_selected_traffic=new_selected_traffic,
        current_tariff=old_tariff,
        current_device_limit=current_device_limit,
        current_traffic_limit=current_traffic_limit,
        carry_addons=carry_addons,
    )
    if same_config:
        return current_expiry_ms + new_dur_ms
    if old_tariff is None:
        raise ValidationError(RENEWAL_CURRENT_TARIFF_UNAVAILABLE)

    return now_ms + new_dur_ms


async def compute_renewal_quote(
    session: AsyncSession,
    *,
    billing_user_id: int,
    key_email: str,
    current_tariff_id: int | None,
    current_selected_device: int | None,
    current_selected_traffic: int | None,
    current_expiry_ms: int,
    now_ms: int,
    new_tariff_id: int,
    new_selected_device: int | None,
    new_selected_traffic: int | None,
    coupon_code: str | None = None,
    current_device_limit: int | None = None,
    current_traffic_limit: int | None = None,
    cleanup_invalid_hold: bool = True,
) -> RenewalQuote:
    """Рассчитывает условия продления или смены тарифа."""
    pricing = await calculate_renewal_pricing(
        session,
        billing_user_id=billing_user_id,
        key_email=key_email,
        tariff_id=int(new_tariff_id),
        coupon_code=coupon_code,
        selected_device_limit=new_selected_device,
        selected_traffic_limit=new_selected_traffic,
        credit_rub=0.0,
        cleanup_invalid_hold=cleanup_invalid_hold,
    )
    duration_days = pricing.duration_days
    eff_dev = pricing.selected_device_limit
    eff_trf = pricing.selected_traffic_limit
    old_tariff = getattr(pricing, "current_tariff", None)
    current_snapshot = getattr(pricing, "current_key_snapshot", None)
    if current_snapshot:
        current_tariff_id = current_snapshot["tariff_id"]
        current_selected_device = current_snapshot["selected_device_limit"]
        current_selected_traffic = current_snapshot["selected_traffic_limit"]
        current_device_limit = current_snapshot["current_device_limit"]
        current_traffic_limit = current_snapshot["current_traffic_limit"]
        current_expiry_ms = normalize_expiry_ms(current_snapshot["expiry_time"])

    is_switch = not await _is_same_config(
        session,
        current_tariff_id=current_tariff_id,
        current_selected_device=current_selected_device,
        current_selected_traffic=current_selected_traffic,
        new_tariff_id=new_tariff_id,
        new_selected_device=eff_dev,
        new_selected_traffic=eff_trf,
        current_tariff=old_tariff,
        current_device_limit=current_device_limit,
        current_traffic_limit=current_traffic_limit,
    )
    if is_switch:
        from services.tariffs.cooldown import ensure_tariff_switch_available

        ensure_tariff_switch_available(pricing, now_ms=now_ms)

    new_expiry = await compute_renewal_expiry(
        session,
        now_ms=now_ms,
        current_expiry_ms=current_expiry_ms,
        current_tariff_id=current_tariff_id,
        current_selected_device=current_selected_device,
        current_selected_traffic=current_selected_traffic,
        new_tariff_id=new_tariff_id,
        new_selected_device=eff_dev,
        new_selected_traffic=eff_trf,
        new_duration_days=duration_days,
        current_tariff=old_tariff,
        current_device_limit=current_device_limit,
        current_traffic_limit=current_traffic_limit,
    )

    full_price = int(pricing.final_price_rub)

    if not is_switch:
        return RenewalQuote(
            is_switch=False,
            duration_days=duration_days,
            selected_device_limit=eff_dev,
            selected_traffic_limit=eff_trf,
            total_gb=pricing.total_gb,
            new_full_price_rub=full_price,
            credit_rub=0,
            net_cost_rub=full_price,
            refund_to_balance_rub=0,
            new_expiry_ms=new_expiry,
            coupon_id=pricing.coupon_id,
            applied_coupon_code=pricing.applied_coupon_code,
            carried_addons_rub=pricing.carried_addons_rub,
            carried_device_limit=pricing.carried_device_limit,
            carried_traffic_limit=pricing.carried_traffic_limit,
        )

    cashback_operation = renewal_cashback_operation(
        True, (old_tariff or {}).get("group_code"), current_expiry_ms, now_ms
    )
    credit = int(
        round(
            await compute_remaining_credit(
                session,
                now_ms=now_ms,
                current_expiry_ms=current_expiry_ms,
                current_tariff_id=current_tariff_id,
                current_selected_device=current_selected_device,
                current_selected_traffic=current_selected_traffic,
                current_device_limit=current_device_limit,
                current_traffic_limit=current_traffic_limit,
                current_tariff=old_tariff,
                cashback_basis=getattr(pricing, "cashback_basis", None),
            )
        )
    )
    from core.bootstrap import MODES_CONFIG

    keep_period = bool(MODES_CONFIG.get("RENEWAL_SWITCH_KEEP_PERIOD", False))
    if keep_period and (
        (old_tariff or {}).get("group_code") == "trial" or await _is_trial_tariff(session, current_tariff_id)
    ):
        keep_period = False
    remaining_ms = max(0, int(current_expiry_ms) - int(now_ms))
    if keep_period and remaining_ms > 0 and duration_days > 0:
        remaining_days = remaining_ms / _DAY_MS
        cost_for_remaining = int(round(full_price * remaining_days / duration_days))
        net_cost = cost_for_remaining - credit
        withheld = refund_cashback(getattr(pricing, "cashback_basis", None), remaining_ms, credit, -net_cost)
        net_cost += withheld
        return RenewalQuote(
            is_switch=True,
            cashback_operation=cashback_operation,
            duration_days=duration_days,
            selected_device_limit=eff_dev,
            selected_traffic_limit=eff_trf,
            total_gb=pricing.total_gb,
            new_full_price_rub=full_price,
            credit_rub=credit,
            net_cost_rub=net_cost,
            refund_to_balance_rub=max(0, -net_cost),
            new_expiry_ms=int(current_expiry_ms),
            coupon_id=pricing.coupon_id,
            applied_coupon_code=pricing.applied_coupon_code,
            credit_value_rub=credit,
            keeps_period=True,
            cashback_withheld_rub=withheld,
        )

    credit_as_days = bool(MODES_CONFIG.get("RENEWAL_CREDIT_AS_DAYS", False))
    if credit_as_days and credit > 0 and full_price > 0 and duration_days > 0:
        extra_days = int(credit * duration_days // full_price)
        if extra_days > 0:
            return RenewalQuote(
                is_switch=True,
                cashback_operation=cashback_operation,
                duration_days=duration_days,
                selected_device_limit=eff_dev,
                selected_traffic_limit=eff_trf,
                total_gb=pricing.total_gb,
                new_full_price_rub=full_price,
                credit_rub=0,
                net_cost_rub=full_price,
                refund_to_balance_rub=0,
                new_expiry_ms=new_expiry + extra_days * _DAY_MS,
                coupon_id=pricing.coupon_id,
                applied_coupon_code=pricing.applied_coupon_code,
                credit_days=extra_days,
                credit_value_rub=credit,
            )

    net_cost = full_price - credit
    withheld = refund_cashback(getattr(pricing, "cashback_basis", None), remaining_ms, credit, -net_cost)
    net_cost += withheld

    return RenewalQuote(
        is_switch=True,
        cashback_operation=cashback_operation,
        duration_days=duration_days,
        selected_device_limit=eff_dev,
        selected_traffic_limit=eff_trf,
        total_gb=pricing.total_gb,
        new_full_price_rub=full_price,
        credit_rub=credit,
        net_cost_rub=net_cost,
        cashback_withheld_rub=withheld,
        refund_to_balance_rub=max(0, -net_cost),
        new_expiry_ms=new_expiry,
        coupon_id=pricing.coupon_id,
        applied_coupon_code=pricing.applied_coupon_code,
        credit_value_rub=credit,
    )


def renewal_cashback_operation(is_switch: bool, current_group: str | None, current_expiry_ms: int, now_ms: int) -> str:
    """Определяет вид покупки при продлении или смене тарифа."""
    if is_switch and current_group == "trial":
        return "tariff_purchase"
    if is_switch and current_expiry_ms > now_ms:
        return "tariff_switch"
    return "key_renewal"


def renewal_key_snapshot(key) -> dict:
    """Фиксирует параметры ключа для проверки котировки продления."""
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
    )
    snapshot = {field: key.get(field) if isinstance(key, dict) else getattr(key, field, None) for field in fields}
    snapshot["is_frozen"] = bool(
        key.get("is_frozen", False) if isinstance(key, dict) else getattr(key, "is_frozen", False)
    )
    revision = (
        key.get("cashback_basis_revision") if isinstance(key, dict) else getattr(key, "cashback_basis_revision", None)
    )
    if isinstance(revision, str):
        snapshot["cashback_basis_revision"] = revision
    return snapshot


async def execute_renewal(
    session: AsyncSession,
    billing_user_id: int,
    client_id: str,
    key_email: str,
    key_server_id: str,
    tariff_id: int,
    new_expiry_time: int,
    total_gb: int,
    cost: float,
    selected_device_limit: int | None = None,
    selected_traffic_limit: int | None = None,
    selected_price_rub: int | None = None,
    coupon_id: int | None = None,
    expected_expiry_time: int | None = None,
    expected_key_snapshot: dict | None = None,
    carry_addons: bool = True,
    renewal_duration_days: int | None = None,
    coupon_paid_quote: bool = False,
    cashback_withheld_rub: int = 0,
    gift_paid_rub: int = 0,
) -> RenewalResult:
    """Продлевает ключ на кластере и обновляет базу."""
    owner_ref = billing_user_id if isinstance(billing_user_id, TelegramId) else UserId(billing_user_id)
    owner = await resolve_user_optional(session, owner_ref)
    if owner is None:
        raise NotFoundError("Пользователь не найден")
    billing_user_id = UserId(owner.id)

    invoice_id, previous = await renewal_invoice(session, billing_user_id, client_id, tariff_id, cost)
    if previous is not None:
        return RenewalResult(ok=True, **previous)

    tariff = await get_tariff_by_id(session, tariff_id)
    if not tariff or not tariff.get("is_active", True):
        raise NotFoundError(f"Тариф с id={tariff_id} не найден")

    key_info = await get_key_details(session, key_email)
    quoted_snapshot = (
        dict(expected_key_snapshot) if expected_key_snapshot is not None else renewal_key_snapshot(key_info or {})
    )
    quoted_snapshot["is_frozen"] = bool(quoted_snapshot.get("is_frozen", False))
    current_key = await lock_owned_key_for_operation(session, owner.id, client_id, key_email)
    if (
        current_key is None
        or current_key.client_id != client_id
        or not key_info
        or key_info.get("user_id") != owner.id
        or key_info.get("client_id") != client_id
    ):
        raise NotFoundError(f"Ключ {client_id} не найден в БД")
    if current_key.is_frozen:
        raise ValidationError(RENEWAL_FROZEN_UNAVAILABLE)
    if renewal_key_snapshot(current_key) != quoted_snapshot or (
        expected_expiry_time is not None
        and normalize_expiry_ms(current_key.expiry_time) != normalize_expiry_ms(expected_expiry_time)
    ):
        raise ServiceError("Подписка изменилась после расчёта. Откройте продление заново.")
    renewal_scope = await resolve_key_renewal_scope(session, current_key, tariff)

    final_device, final_traffic = _resolve_effective_limits(
        tariff,
        selected_device_limit,
        selected_traffic_limit,
    )
    key_info = {**key_info, **renewal_key_snapshot(current_key)}
    current_tariff = await resolve_key_renewal_tariff(session, current_key)
    is_switch = not await _is_same_config(
        session,
        current_tariff_id=current_key.tariff_id,
        current_selected_device=current_key.selected_device_limit,
        current_selected_traffic=current_key.selected_traffic_limit,
        new_tariff_id=tariff_id,
        new_selected_device=final_device,
        new_selected_traffic=final_traffic,
        current_tariff=current_tariff,
        current_device_limit=current_key.current_device_limit,
        current_traffic_limit=current_key.current_traffic_limit,
        carry_addons=carry_addons,
    )
    current_expiry_ms = normalize_expiry_ms(current_key.expiry_time)
    if current_tariff is None and current_expiry_ms > int(datetime.now(UTC).timestamp() * 1000):
        if is_switch:
            raise ValidationError(RENEWAL_CURRENT_TARIFF_UNAVAILABLE)
        duration = int(renewal_duration_days if renewal_duration_days is not None else tariff.get("duration_days") or 0)
        if duration <= 0:
            raise ValidationError("Некорректная длительность продления")
        new_expiry_time = max(int(new_expiry_time), current_expiry_ms + duration * _DAY_MS)
    if is_switch:
        from services.tariffs.cooldown import ensure_tariff_switch_available

        ensure_tariff_switch_available(current_key)

    from services.addons import CarriedAddons, resolve_carried_addons
    from services.operations import renew_key_in_cluster
    from services.tariffs.tariff_display import GB, get_effective_limits_for_key

    carried = (
        resolve_carried_addons(tariff, key_info, final_device, final_traffic, current_tariff=current_tariff or tariff)
        if carry_addons
        else CarriedAddons()
    )
    carried_device = carried.device_limit if carried.device_limit is not None else final_device
    carried_traffic = carried.traffic_gb if carried.traffic_gb is not None else final_traffic

    if tariff.get("configurable"):
        sel_trf = int(carried_traffic) if carried_traffic is not None else None
        sel_dev = int(carried_device) if carried_device is not None else None
        device_eff, traffic_bytes_eff = await get_effective_limits_for_key(
            session=session,
            tariff_id=tariff_id,
            selected_device_limit=sel_dev,
            selected_traffic_gb=sel_trf,
        )
        traffic_gb_eff = int(traffic_bytes_eff / GB) if traffic_bytes_eff else 0
        total_gb = traffic_gb_eff
    else:
        device_eff = carried_device
        traffic_gb_eff = int(carried_traffic) if carried_traffic is not None else 0
        total_gb = traffic_gb_eff

    previous_basis = getattr(current_key, "cashback_basis", None)
    replace_period = is_switch or not carry_addons or new_expiry_time < current_expiry_ms
    carried_credit = 0
    if replace_period:
        remaining_credit = await compute_remaining_credit(
            session,
            now_ms=int(datetime.now(UTC).timestamp() * 1000),
            current_expiry_ms=current_expiry_ms,
            current_tariff_id=current_key.tariff_id,
            current_selected_device=current_key.selected_device_limit,
            current_selected_traffic=current_key.selected_traffic_limit,
            current_device_limit=current_key.current_device_limit,
            current_traffic_limit=current_key.current_traffic_limit,
            current_tariff=current_tariff,
            cashback_basis=previous_basis,
        )
        carried_credit = round(remaining_credit)

    current_subgroup = current_tariff.get("subgroup_title") if current_tariff else None
    target_subgroup = tariff.get("subgroup_title")

    cluster_id = renewal_scope.cluster_name

    async with session.begin_nested():
        if cost > 0:
            debited = await update_balance(session, billing_user_id, -cost)
            if debited is None:
                raise InsufficientFundsError("Недостаточно средств для продления. Средства не списаны.")

        if coupon_id is not None:
            from services.coupons import reserve_percent_coupon

            await reserve_percent_coupon(
                session, coupon_id, billing_user_id, tariff_id=int(tariff_id), paid_quote=coupon_paid_quote
            )

        renewed_ok = await renew_key_in_cluster(
            cluster_id=cluster_id,
            email=key_email,
            client_id=client_id,
            new_expiry_time=new_expiry_time,
            total_gb=total_gb,
            session=session,
            hwid_device_limit=device_eff,
            reset_traffic=True,
            target_subgroup=target_subgroup,
            old_subgroup=current_subgroup,
            plan=tariff_id,
        )
        if not renewed_ok:
            raise ServiceError("Не удалось продлить подписку на сервере. Средства не списаны.")

        key_row = await get_key_details(session, key_email)
        effective_client_id = key_row["client_id"] if key_row else client_id

        billing_user_id = await resolve_key_operation_owner(session, billing_user_id, effective_client_id, key_email)
        if billing_user_id is None:
            raise NotFoundError("Владелец подписки изменился. Откройте её заново.")
        await update_key_expiry(
            session,
            effective_client_id,
            new_expiry_time,
            price_rub=float(cost),
            user_id=billing_user_id,
            tariff_id=tariff_id,
        )
        from database.keys import invalidate_keys_list

        await invalidate_keys_list(session, billing_user_id)

        new_dev = tariff.get("device_limit")
        new_trf = tariff.get("traffic_limit")
        last_tariff_change_at = datetime.now(UTC).replace(tzinfo=None) if is_switch else None

        if tariff.get("configurable"):
            await update_key_renewal_snapshot(
                session,
                key_email,
                tariff_id=tariff_id,
                apply_limits=False,
                last_tariff_change_at=last_tariff_change_at,
            )
        else:
            await update_key_renewal_snapshot(
                session,
                key_email,
                tariff_id=tariff_id,
                selected_device_limit=None if new_dev is None else new_dev,
                current_device_limit=None if new_dev is None else carried_device,
                selected_traffic_limit=None if new_trf is None else new_trf,
                current_traffic_limit=None if new_trf is None else carried_traffic,
                apply_limits=True,
                last_tariff_change_at=last_tariff_change_at,
            )
        if cost < 0:
            await update_balance(session, billing_user_id, -cost)

        if tariff.get("configurable"):
            cfg = normalize_tariff_config(tariff)
            raw_device_opts = cfg.get("device_options") or tariff.get("device_options") or []
            raw_traffic_opts = cfg.get("traffic_options_gb") or tariff.get("traffic_options_gb") or []
            has_device = len([v for v in raw_device_opts if _try_int(v) is not None]) > 1
            has_traffic = len([v for v in raw_traffic_opts if _try_int(v) is not None]) > 1

            await save_key_config_with_mode(
                session=session,
                email=key_email,
                selected_devices=final_device,
                selected_traffic_gb=final_traffic,
                total_price=int(selected_price_rub or cost),
                has_device_choice=has_device,
                has_traffic_choice=has_traffic,
                config_mode="renewal",
                user_id=billing_user_id,
            )
            if carried.has_any:
                await update_key_renewal_snapshot(
                    session,
                    key_email,
                    tariff_id=tariff_id,
                    selected_device_limit=final_device,
                    current_device_limit=carried_device,
                    selected_traffic_limit=final_traffic,
                    current_traffic_limit=carried_traffic,
                    apply_limits=True,
                )
            elif has_device or has_traffic:
                await reset_key_current_limits_to_selected(session, effective_client_id, user_id=billing_user_id)

        operation = renewal_cashback_operation(
            is_switch,
            (current_tariff or {}).get("group_code"),
            current_expiry_ms,
            int(datetime.now(UTC).timestamp() * 1000),
        )
        await record_paid_purchase(
            session,
            billing_user_id,
            cost,
            operation,
            effective_client_id,
            previous_expiry_ms=current_expiry_ms,
            new_expiry_ms=new_expiry_time,
            previous_basis=previous_basis,
            switched=replace_period,
            carried_credit_rub=carried_credit + gift_paid_rub,
            cashback_withheld_rub=cashback_withheld_rub,
        )
        new_balance = float(await get_balance(session, billing_user_id))

        if invoice_id is not None:
            session.add(
                RenewalReceipt(
                    invoice_payment_id=invoice_id,
                    user_id=billing_user_id,
                    original_client_id=client_id,
                    client_id=effective_client_id,
                    tariff_id=tariff_id,
                    charged_rub=int(cost),
                    base_price_rub=int(selected_price_rub or cost),
                    balance_rub=new_balance,
                    new_expiry_time=new_expiry_time,
                )
            )
        await _notify_web_renewal(session, billing_user_id, key_email, effective_client_id, new_expiry_time)

        return RenewalResult(
            ok=True,
            client_id=effective_client_id,
            tariff_id=tariff_id,
            charged_rub=int(cost),
            balance_rub=new_balance,
            new_expiry_time=new_expiry_time,
            base_price_rub=int(selected_price_rub or cost),
            final_price_rub=int(cost),
        )


async def _notify_web_renewal(
    session: AsyncSession,
    billing_user_id: int,
    key_email: str,
    client_id: str,
    new_expiry_time: int,
) -> None:
    """Пишет в кабинет «подписка продлена» со ссылкой на эту подписку."""
    try:
        from database.web_notifications import notify_web

        expiry = datetime.fromtimestamp(new_expiry_time / 1000, tz=UTC).strftime("%d.%m.%Y")
        await notify_web(
            session,
            user_ref=billing_user_id,
            type="key_renewed",
            template_vars={"email": key_email, "expiry": expiry},
            data={
                "email": key_email,
                "client_id": client_id,
                "href": f"/dashboard?tab=keys&subKey={quote(str(client_id))}",
            },
        )
    except Exception as e:
        logger.warning("[Keys] Ошибка web-уведомления о продлении {}: {}", key_email, e)


def _try_int(v: Any) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


@dataclass
class CreatedVpnKey:
    """Результат создания ключа без отправки сообщений."""

    client_id: str
    email: str
    cluster_id: str
    final_link: str
    key_record: dict
    price_charged: int


async def create_vpn_key_headless(
    session: AsyncSession,
    tg_id: int,
    expiry_time: datetime,
    *,
    plan: int | None = None,
    selected_device_limit: int | None = None,
    selected_traffic_gb: int | None = None,
    selected_price_rub: int | None = None,
    skip_balance_charge: bool = False,
    gift_paid_rub: int = 0,
    is_trial: bool = False,
    trial_order: dict | None = None,
    forced_cluster: str | None = None,
    forced_client_id: str | None = None,
    forced_email: str | None = None,
) -> CreatedVpnKey:
    """Создаёт VPN-ключ без обработки Telegram-сообщений."""
    from handlers.utils import generate_random_email
    from services.clusters import select_cluster
    from services.operations import create_key_on_cluster
    from services.tariffs.tariff_display import (
        get_effective_limits_for_key,
        resolve_price_to_charge,
    )

    owner = await resolve_user_optional(session, tg_id)
    if owner is None:
        raise NotFoundError(f"Пользователь не найден: {tg_id}")
    tg_id = UserId(owner.id)

    if selected_price_rub is not None:
        price_to_charge = int(selected_price_rub)
    else:
        resolved = await resolve_price_to_charge(session, {})
        price_to_charge = int(resolved or 0)

    paid_purchase = price_to_charge > 0 and not skip_balance_charge
    if trial_order is not None and not (paid_purchase and is_trial):
        raise ValidationError("Пробный счёт не соответствует условиям активации")
    receipt = None
    if paid_purchase and (not is_trial or trial_order is not None):
        receipt = await prepare_purchase_receipt(
            session,
            tg_id,
            plan,
            price_to_charge,
            trial_order=trial_order,
            client_id=forced_client_id,
            email=forced_email,
            cluster=forced_cluster,
            devices=selected_device_limit,
            traffic=selected_traffic_gb,
        )
        if receipt is not None and receipt.client_id:
            key = await get_key_by_client_id(session, receipt.client_id, tg_id)
            previous = await get_key_details(session, key.email) if key else None
            if not previous or previous.get("user_id") != tg_id or previous.get("client_id") != receipt.client_id:
                raise ValidationError("Выданная по счёту подписка недоступна")
            return CreatedVpnKey(
                client_id=receipt.client_id,
                email=key.email,
                cluster_id=key.server_id,
                final_link=previous.get("link") or "",
                key_record=previous,
                price_charged=receipt.charged_rub,
            )

    if is_trial:
        if receipt is None:
            await get_checkout_balance(session, tg_id, lock=True)
        trial_status = await get_trial(session, tg_id)
        if trial_status not in (0, -1) and (trial_order is not None or await _is_trial_tariff(session, plan)):
            raise ValidationError("Пробный период уже использован")

    key_name = forced_email or await generate_random_email(session=session)
    client_id = forced_client_id or str(uuid.uuid4())
    email = key_name.lower()
    expiry_timestamp = int(expiry_time.timestamp() * 1000)

    device_limit, traffic_limit_bytes = await get_effective_limits_for_key(
        session=session,
        tariff_id=plan,
        selected_device_limit=selected_device_limit,
        selected_traffic_gb=selected_traffic_gb,
    )
    if device_limit is None:
        device_limit = 0
    if traffic_limit_bytes is None:
        traffic_limit_bytes = 0

    if forced_cluster:
        cluster_id = forced_cluster
    else:
        cluster_result = await select_cluster(session, tariff_id=plan, is_trial=is_trial)
        cluster_id = cluster_result.cluster_name

    async def debit() -> None:
        logger.info(f"[Key Creation] Списание с баланса user={tg_id}: -{price_to_charge} ₽")
        if await update_balance(session, tg_id, -price_to_charge) is None:
            raise InsufficientFundsError("Недостаточно средств на балансе")

    async with session.begin_nested() if paid_purchase else nullcontext():
        if paid_purchase and (receipt is None or is_trial):
            await debit()

        await create_key_on_cluster(
            cluster_id=cluster_id,
            tg_id=tg_id,
            client_id=client_id,
            email=email,
            expiry_timestamp=expiry_timestamp,
            plan=plan,
            session=session,
            hwid_limit=device_limit,
            traffic_limit_bytes=traffic_limit_bytes,
            is_trial=is_trial,
            reuse_existing=bool(forced_client_id and forced_email),
        )
        logger.info(f"[Key Creation] Ключ создан на кластере {cluster_id} для пользователя {tg_id}")

        await update_key_post_creation_snapshot(
            session,
            user_id=owner.id,
            email=email,
            selected_device_limit=selected_device_limit,
            selected_traffic_limit=selected_traffic_gb,
            selected_price_rub=price_to_charge,
        )

        key_record = await get_key_details(session, email)
        if not key_record or key_record.get("user_id") != owner.id:
            raise ValidationError(f"Ключ не найден после создания: {email}")
        final_link = key_record.get("link", "") or ""

        if is_trial and trial_status in (0, -1):
            await update_trial(session, tg_id, 1)

        client_id = key_record.get("client_id") or client_id
        if paid_purchase:
            if receipt is not None and not is_trial:
                await debit()
            await record_paid_purchase(session, tg_id, price_to_charge, "tariff_purchase", client_id)
            if receipt is not None:
                balance = await get_checkout_balance(session, tg_id)
                if balance is None:
                    raise NotFoundError("Владелец оплаченной подписки не найден")
                receipt.client_id = client_id
                receipt.balance_rub = balance
                receipt.new_expiry_time = expiry_timestamp
                session.add(receipt)
        else:
            await record_paid_purchase(
                session, tg_id, 0, "tariff_purchase", client_id, carried_credit_rub=gift_paid_rub
            )

    return CreatedVpnKey(
        client_id=client_id,
        email=email,
        cluster_id=cluster_id,
        final_link=final_link,
        key_record=key_record,
        price_charged=int(price_to_charge or 0),
    )
