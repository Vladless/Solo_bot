from datetime import UTC, datetime


def utc_now_naive() -> datetime:
    """Возвращает время UTC для полей без часового пояса."""
    return datetime.now(UTC).replace(tzinfo=None)
