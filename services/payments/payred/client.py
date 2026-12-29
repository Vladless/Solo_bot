import asyncio
import re

from decimal import Decimal, InvalidOperation
from math import ceil
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit

import aiohttp

from core.settings import payred_config as config


_API_URL = "https://api.payred.io/v1/invoices"
_retry_deadlines: dict[str, tuple[float, int]] = {}
_retry_lock = Lock()


class PayredAPIError(ValueError):
    def __init__(self, message: str, *, status: int | None = None, retry_after: int | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


def _check_retry_after(project_id: str, *, status: int = 429, delay: int = 0) -> None:
    """Соблюдает наиболее поздний срок повтора, полученный для проекта."""
    with _retry_lock:
        now = monotonic()
        deadline, saved_status = _retry_deadlines.get(project_id, (0.0, status))
        if delay > 0 and now + delay > deadline:
            deadline, saved_status = now + delay, status
            _retry_deadlines[project_id] = (deadline, saved_status)
        if deadline > now:
            raise PayredAPIError(
                f"PayRed просит повторить запрос позже (HTTP {saved_status}).",
                status=saved_status,
                retry_after=ceil(deadline - now),
            )
        _retry_deadlines.pop(project_id, None)


def rub_amount(value) -> Decimal:
    """Проверяет рублёвую сумму с точностью до копейки."""
    try:
        amount = Decimal(str(value))
        if amount.is_finite() and amount > 0:
            rounded = amount.quantize(Decimal("0.01"))
            if amount == rounded and Decimal(str(float(rounded))) == rounded:
                return rounded
    except (InvalidOperation, ValueError):
        pass
    raise PayredAPIError("Укажите положительную сумму в рублях с точностью до копейки.")


def _invoice_id(value) -> str:
    """Проверяет идентификатор счёта PayRed."""
    value = str(value)
    if not re.fullmatch(r"[1-9][0-9]*", value):
        raise PayredAPIError("Некорректный номер счёта PayRed.")
    return value


def validate_invoice(response: dict, *, order_id: str, amount, invoice_id: str | None = None) -> tuple[str, str]:
    """Сверяет реквизиты счёта с сохранённым заказом и проектом."""
    invoice = response.get("invoice") if isinstance(response, dict) else None
    if not isinstance(invoice, dict):
        raise PayredAPIError("PayRed вернул некорректный ответ о счёте.")
    remote_id = _invoice_id(invoice.get("id"))
    status = invoice.get("status")
    expected_mode = {"test": "sandbox", "live": "live"}.get(config.PAYRED_ENVIRONMENT)
    if (
        not expected_mode
        or response.get("mode") != expected_mode
        or invoice.get("environment") != config.PAYRED_ENVIRONMENT
        or str(invoice.get("projectId")) != config.PAYRED_PROJECT_ID
        or invoice.get("orderId") != order_id
        or (invoice_id is not None and remote_id != _invoice_id(invoice_id))
        or invoice.get("currency") != "RUB"
        or rub_amount(invoice.get("amount")) != rub_amount(amount)
        or status not in ("pending", "paid", "expired", "cancelled")
    ):
        raise PayredAPIError("Данные счёта PayRed расходятся с сохранённым заказом.")
    return remote_id, status


def checkout_url(response: dict) -> str:
    """Проверяет ссылку на платёжную форму PayRed."""
    value = response.get("checkoutUrl")
    if isinstance(value, str) and value.isprintable() and value == value.strip() and "\\" not in value:
        try:
            url = urlsplit(value)
            if url.scheme == "https" and url.netloc.lower() in {"go.payred.io", "go.payred.io:443"}:
                return value
        except ValueError:
            pass
    raise PayredAPIError("PayRed вернул некорректную ссылку на оплату.")


async def _request(method: str, url: str, *, payload: dict | None = None) -> dict:
    """Выполняет запрос к проекту, повторяя временный сбой."""
    if not config.credentials_ready():
        raise PayredAPIError("Проверьте реквизиты проекта PayRed.")
    project_id = config.PAYRED_PROJECT_ID
    headers = {"Authorization": f"Bearer {config.PAYRED_KEY}", "Accept": "application/json"}
    if payload is not None:
        headers["Idempotency-Key"] = payload["orderId"]
    timeout = aiohttp.ClientTimeout(total=10)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        for attempt in range(2):
            _check_retry_after(project_id)
            delay = 1
            try:
                async with session.request(
                    method, url, json=payload, headers=headers, allow_redirects=False
                ) as response:
                    status = response.status
                    if status == 200 or (method == "POST" and status == 201):
                        data = await response.json(content_type=None)
                        if isinstance(data, dict):
                            return data
                        raise PayredAPIError("PayRed вернул некорректный ответ.", status=status)
                    retry_after = response.headers.get("Retry-After")
                    if status in {429, 503} and retry_after is not None and re.fullmatch(r"[0-9]{1,12}", retry_after):
                        delay = int(retry_after)
                        _check_retry_after(project_id, status=status, delay=delay)
                    if attempt or status not in {429, 500, 502, 503, 504}:
                        raise PayredAPIError(f"Ошибка PayRed (HTTP {status}).", status=status)
            except PayredAPIError:
                raise
            except (aiohttp.ClientConnectionError, aiohttp.ClientPayloadError, TimeoutError) as exc:
                if attempt:
                    raise PayredAPIError("Не удалось связаться с PayRed.") from exc
            except (aiohttp.ClientError, ValueError) as exc:
                raise PayredAPIError("PayRed вернул некорректный ответ.") from exc
            await asyncio.sleep(delay)
    raise PayredAPIError("Не удалось связаться с PayRed.")


async def create_remote_invoice(payload: dict) -> dict:
    """Выставляет счёт с постоянным ключом идемпотентности заказа."""
    order_id = payload.get("orderId")
    if not isinstance(order_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,100}", order_id):
        raise PayredAPIError("Некорректный идентификатор заказа PayRed.")
    if payload.get("environment", config.PAYRED_ENVIRONMENT) != config.PAYRED_ENVIRONMENT:
        raise PayredAPIError("Среда счёта отличается от настроек проекта PayRed.")
    return await _request("POST", _API_URL, payload=payload)


async def get_remote_invoice(invoice_id: str) -> dict:
    """Получает счёт из Merchant API настроенного проекта."""
    return await _request("GET", f"{_API_URL}/{_invoice_id(invoice_id)}")
