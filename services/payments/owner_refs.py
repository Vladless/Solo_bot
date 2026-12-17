import hashlib
import re

from database.access.resolution import TelegramId, UserId


def payment_order_id(order_id: str, metadata: dict | None) -> str:
    """Различает заказы одного клиента за одну секунду, сохраняя прежние номера без ключа."""
    data = metadata or {}
    if data.get("payment_flow") == "gift_create" and data.get("gift_create_operation_id"):
        key = f"gifts.create:{data['gift_create_operation_id']}"
    elif data.get("payment_flow") == "trial_purchase" and data.get("trial_operation_id"):
        key = f"tariffs.trial:{data['trial_operation_id']}"
    elif (
        data.get("payment_flow") == "balance_topup"
        and data.get("balance_topup_operation_id")
        and data.get("balance_topup_provider_id")
    ):
        key = f"{data['balance_topup_provider_id']}:{data['balance_topup_operation_id']}"
    else:
        return order_id
    return f"{order_id}_{hashlib.sha256(key.encode()).hexdigest()[:16]}"


def payment_owner_token(user_ref: int) -> str:
    """Кодирует ссылку на владельца платёжного счёта."""
    if isinstance(user_ref, UserId):
        if user_ref <= 0:
            raise ValueError("Billing user ID must be positive")
        return f"u{int(user_ref)}"
    return str(int(user_ref))


def parse_payment_owner(value: object) -> int:
    """Определяет тип и номер владельца по платёжному токену."""
    if isinstance(value, UserId | TelegramId):
        return value
    token = str(value).strip()
    if re.fullmatch(r"u[1-9][0-9]*", token):
        return UserId(token[1:])
    if re.fullmatch(r"-?[0-9]+", token):
        return TelegramId(token)
    raise ValueError("Invalid payment owner token")


def payment_owner_from_label(label: str) -> int:
    match = re.match(r"^(u[1-9][0-9]*|-?[0-9]+)-", label)
    if match is None:
        raise ValueError("Invalid payment label")
    return parse_payment_owner(match[1])
