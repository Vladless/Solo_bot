from decimal import ROUND_HALF_UP, Decimal


def unused_cashback(basis: list | None, remaining_ms: int) -> Decimal:
    """Считает бонус за оставшуюся часть каждого оплаченного периода."""
    remaining = Decimal(0)
    for period in basis or ():
        duration = period["duration_ms"]
        unused_ms = min(duration, max(0, remaining_ms - period["end_offset_ms"]))
        remaining += Decimal(period["reward_rub"]) * unused_ms / duration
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
) -> list[dict]:
    """Переносит интервалы бонусов на новый срок подписки."""
    if new_remaining_ms <= 0:
        return []
    if switched:
        carry = max(Decimal(0), unused_cashback(basis, old_remaining_ms) - withheld)
        amount = carry + reward
        if amount == 0:
            return []
        return [{"duration_ms": new_remaining_ms, "end_offset_ms": 0, "reward_rub": str(amount)}]

    appended_ms = max(0, new_remaining_ms - old_remaining_ms)
    periods = [
        {**period, "end_offset_ms": period["end_offset_ms"] + appended_ms}
        for period in basis or ()
        if old_remaining_ms > period["end_offset_ms"]
    ]
    duration = appended_ms or new_remaining_ms
    if reward > 0:
        for period in periods:
            if period["end_offset_ms"] == 0 and period["duration_ms"] == duration:
                period["reward_rub"] = str(Decimal(period["reward_rub"]) + reward)
                break
        else:
            periods.append({"duration_ms": duration, "end_offset_ms": 0, "reward_rub": str(reward)})
    return periods
