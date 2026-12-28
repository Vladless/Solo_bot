from decimal import ROUND_HALF_UP, Decimal


def _unused_ms(period: dict, remaining_ms: int) -> int:
    """Возвращает неиспользованное время одного периода."""
    return min(period["duration_ms"], max(0, remaining_ms - period["end_offset_ms"]))


def unused_payment(basis: list | None, remaining_ms: int) -> tuple[Decimal, int]:
    """Возвращает остаток оплаты и срок без истории списаний."""
    paid = Decimal(0)
    legacy_ms = 0
    tracked = False
    for period in basis or ():
        if "paid_rub" in period:
            tracked = True
            paid += Decimal(period["paid_rub"]) * _unused_ms(period, remaining_ms) / period["duration_ms"]
            if "legacy_ms" in period:
                before = remaining_ms - period["end_offset_ms"] - period["duration_ms"]
                legacy_ms = min(period["legacy_ms"], max(0, before))
    return paid, legacy_ms if tracked else remaining_ms


def unused_cashback(basis: list | None, remaining_ms: int) -> Decimal:
    """Считает бонус за оставшуюся часть каждого оплаченного периода."""
    remaining = Decimal(0)
    for period in basis or ():
        remaining += Decimal(period["reward_rub"]) * _unused_ms(period, remaining_ms) / period["duration_ms"]
    return remaining


def refund_cashback(basis: list | None, remaining_ms: int, credit_rub: int, refund_rub: int) -> int:
    """Определяет долю фактического бонуса в денежном возврате."""
    if not basis or credit_rub <= 0 or refund_rub <= 0:
        return 0
    share = unused_cashback(basis, remaining_ms) * refund_rub / credit_rub
    return min(refund_rub, int(share.to_integral_value(rounding=ROUND_HALF_UP)))


def roll_cashback_basis(
    basis: list | None,
    old_remaining_ms: int,
    new_remaining_ms: int,
    reward: int,
    *,
    switched: bool = False,
    withheld: int = 0,
    paid_rub: float | None = None,
) -> list[dict]:
    """Переносит оплаты и бонусы на новый срок подписки."""
    if new_remaining_ms <= 0:
        return []
    if switched:
        carry = max(Decimal(0), unused_cashback(basis, old_remaining_ms) - withheld)
        reward = carry + reward
        basis = None
        old_remaining_ms = 0

    appended_ms = max(0, new_remaining_ms - old_remaining_ms)
    periods = [
        {**period, "end_offset_ms": period["end_offset_ms"] + appended_ms}
        for period in basis or ()
        if old_remaining_ms > period["end_offset_ms"]
    ]
    duration = appended_ms or new_remaining_ms
    tracked = any("paid_rub" in period for period in periods)
    if not tracked and not appended_ms:
        paid_rub = None

    if reward or paid_rub is not None:
        for period in periods:
            if period["end_offset_ms"] == 0 and period["duration_ms"] == duration:
                break
        else:
            period = {"duration_ms": duration, "end_offset_ms": 0, "reward_rub": "0"}
            periods.append(period)
        period["reward_rub"] = str(Decimal(period["reward_rub"]) + reward)
        if paid_rub is not None:
            if not tracked and old_remaining_ms:
                period["legacy_ms"] = old_remaining_ms
            payment = max(Decimal(0), Decimal(str(paid_rub)))
            period["paid_rub"] = str(Decimal(period.get("paid_rub", "0")) + payment)
    return periods
