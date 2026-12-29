import re

from logger import logger
from services.payments.kassai_autopay.client import KassaIClient


async def resolve_sberpay_method() -> int | None:
    """Находит единственный активный рублёвый SberPay в списке магазина."""
    try:
        result = await KassaIClient().request("currencies", {})
    except Exception as exc:
        logger.warning("KassaAI: ошибка запроса способов оплаты {}", type(exc).__name__)
        return None
    rows = (result.data or {}).get("currencies")
    if not isinstance(rows, list):
        return None
    ids = set()
    for row in rows:
        if not isinstance(row, dict) or row.get("is_enabled") not in (1, "1"):
            continue
        if str(row.get("currency")).upper() != "RUB":
            continue
        name = re.sub(r"[\s()_-]", "", str(row.get("name")).casefold())
        if not re.fullmatch(r"(?:sber|сбер)(?:pay|п[эе]й)(?:rub)?(?:api)?", name):
            continue
        value = str(row.get("id"))
        if re.fullmatch(r"[1-9][0-9]{0,9}", value):
            ids.add(int(value))
    return ids.pop() if len(ids) == 1 else None
