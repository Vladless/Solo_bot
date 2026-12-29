from datetime import UTC, datetime
from html import escape
from math import ceil, isfinite
from typing import Any

from database.coupons import get_coupon_by_code_ci
from database.temporary_data import create_temporary_data
from database.users import get_balance
from services.coupons import resolve_percent_coupon
from services.errors import ValidationError
from settings.texts import FASTFLOW_COUPON_APPLIED_TEMPLATE


PRICE_KEYS = ("selected_price_rub", "cost", "agreed_extra_price")


def payload_base_price(payload: dict) -> int | None:
    """Возвращает цену корзины по первому заполненному ценовому ключу."""
    for key in PRICE_KEYS:
        raw = payload.get(key)
        if raw is None:
            continue
        try:
            return int(raw)
        except (TypeError, ValueError):
            return None
    return None


def checkout_price(temp_key: str, payload: dict) -> float | None:
    """Возвращает сумму списания для выбранной операции."""
    price_key = {
        "waiting_for_payment": "selected_price_rub",
        "waiting_for_gift_payment": "selected_price_rub",
        "waiting_for_renewal_payment": "cost",
        "waiting_for_addons_payment": "agreed_extra_price",
    }.get(temp_key)
    if price_key is None:
        return None
    raw = payload.get(price_key)
    if raw is None:
        raw = payload_base_price(payload)
    try:
        price = float(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    if (
        temp_key == "waiting_for_renewal_payment"
        and isfinite(price) and price < 0
        and payload.get("coupon_id")
        and payload.get("refund_to_balance_rub") == -price
    ):
        return 0.0
    return price if isfinite(price) and price >= 0 else None


async def apply_checkout_coupon(
    session: Any,
    user_ref: int,
    temp_key: str,
    payload: dict,
    required_amount: int | None,
    coupon_code: str | None = None,
) -> tuple[dict, int | None, str]:
    """Применяет процентный купон к корзине и возвращает её вместе с суммой доплаты."""
    if payload.get("applied_coupon_code") or payload.get("coupon_id") is not None:
        return payload, required_amount, ""

    base_price = payload_base_price(payload)
    if base_price is None:
        return payload, required_amount, ""

    tariff_id = payload.get("tariff_id") if temp_key in {
        "waiting_for_payment", "waiting_for_renewal_payment", "waiting_for_gift_payment"
    } else None
    new_price, discount, coupon_id, code = await resolve_percent_coupon(
        session=session,
        billing_user_id=user_ref,
        base_price_rub=base_price,
        tariff_id=int(tariff_id) if tariff_id else None,
        coupon_code=coupon_code,
    )
    if coupon_id is None or discount <= 0:
        return payload, required_amount, ""

    updated = dict(payload)
    updated["coupon_id"] = int(coupon_id)
    updated["applied_coupon_code"] = str(code or "")
    for key in PRICE_KEYS:
        if key in updated:
            updated[key] = int(new_price)

    if temp_key == "waiting_for_renewal_payment" and payload.get("cashback_operation") == "tariff_switch":
        from services.keys import compute_renewal_quote

        quote = await compute_renewal_quote(
            session,
            billing_user_id=user_ref,
            key_email=payload["email"],
            current_tariff_id=None,
            current_selected_device=None,
            current_selected_traffic=None,
            current_expiry_ms=0,
            now_ms=int(datetime.now(UTC).timestamp() * 1000),
            new_tariff_id=payload["tariff_id"],
            new_selected_device=payload.get("selected_device_limit"),
            new_selected_traffic=payload.get("selected_traffic_limit"),
            coupon_code=code,
        )
        if quote.coupon_id != coupon_id or quote.new_full_price_rub != new_price or not quote.is_switch:
            raise ValidationError("Условия смены тарифа изменились. Выберите тариф заново.")
        updated.update(
            cost=quote.net_cost_rub,
            refund_to_balance_rub=quote.refund_to_balance_rub,
            new_expiry_time=quote.new_expiry_ms,
            cashback_withheld_rub=quote.cashback_withheld_rub,
        )

    balance = await get_balance(session, user_ref)
    required = max(0, ceil(float(updated.get("cost", new_price)) - float(balance)))
    updated["required_amount"] = required
    await create_temporary_data(session, user_ref, temp_key, updated)

    coupon = await get_coupon_by_code_ci(session, str(code or ""))
    note = FASTFLOW_COUPON_APPLIED_TEMPLATE.format(
        code=escape(str(code or "")),
        percent=int(getattr(coupon, "percent", 0) or 0),
        old_price=int(base_price),
        discount=int(discount),
        new_price=int(new_price),
    )
    return updated, required, note
