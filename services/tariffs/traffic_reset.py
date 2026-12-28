from datetime import UTC, datetime


def traffic_strategy(tariff: dict | None) -> str:
    """Возвращает стратегию панели для лимита тарифа."""
    return "MONTH" if (tariff or {}).get("monthly_traffic_reset") else "NO_RESET"


def month_start_ms(now: datetime) -> int:
    """Возвращает начало календарного месяца в UTC."""
    return int(now.astimezone(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)
