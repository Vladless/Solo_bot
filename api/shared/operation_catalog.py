from enum import StrEnum


class AccountOperation(StrEnum):
    """Идентификаторы операций личного кабинета в API и истории подтверждений."""

    RENEW = "subscriptions.renew"
    PURCHASE = "subscriptions.purchase"
    ADDONS = "subscriptions.addons"
    TOP_UP = "balance.topup"
    GIFT_CREATE = "gifts.create"
    GIFT_REDEEM = "gifts.redeem"
    TRIAL = "tariffs.trial"
    COUPON = "coupons.apply"


def operation_versions() -> dict[str, int]:
    """Сообщает версии контрактов независимо от прав и настроек пользователя."""
    return {operation.value: 1 for operation in AccountOperation}
