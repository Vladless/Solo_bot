import hashlib
import inspect
import json
import re
import uuid

from collections.abc import Callable, Iterable
from copy import deepcopy
from decimal import Decimal
from math import isfinite
from typing import Annotated, Literal, Self, TypeGuard
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from core.constants import PAYMENT_SYSTEMS_EXCLUDED
from database.access.resolution import UserId
from database.db import async_session_maker
from database.models import Payment
from database.payments import (
    WEB_PAYMENT_METHOD,
    canonical_payment_provider,
    get_payment_from_db_by_payment_id,
    register_pending_payment,
)
from hooks.hooks import run_hooks
from logger import logger
from services.payments.providers import PROVIDERS_BASE, get_providers_with_hooks, get_web_link_provider_ids


_FLOWS = ("balance_topup", "tariff_purchase", "key_renewal", "key_addons", "gift_create", "trial_purchase")
_PROVIDER_ID = re.compile(r"[A-Z][A-Z0-9_]{0,31}")
_PAYMENT_ID = re.compile(r"(?!stream$)[a-zA-Z0-9_-][a-zA-Z0-9_.:-]{0,127}")
_KEY = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z][a-zA-Z0-9_]{0,47}$")]
_TEXT = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]
_HINT = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1024)]


def _validate_https(url: str) -> str:
    if not isinstance(url, str) or len(url) > 4096 or re.search(r"[\\\s\x00-\x1f\x7f]", url):
        raise ValueError("Некорректная ссылка")
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None or parsed.port == 0:
        raise ValueError("Требуется ссылка HTTPS без реквизитов доступа")
    return url


class _Contract(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)


class _Label(_Contract):
    ru: _TEXT
    en: _TEXT | None = None


class _Hint(_Contract):
    ru: _HINT
    en: _HINT | None = None


class _Option(_Contract):
    value: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
    label: _Label


class _Consent(_Contract):
    key: _KEY
    label: _Label
    url: str | None = None
    required: bool = True

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str | None) -> str | None:
        return _validate_https(value) if value is not None else None


class _Field(_Contract):
    key: _KEY
    type: Literal["text", "email", "tel", "number", "select"]
    label: _Label
    hint: _Hint | None = None
    required: bool = False
    max_length: int | None = Field(default=None, ge=1, le=1024)
    min: float | None = None
    max: float | None = None
    options: list[_Option] | None = Field(default=None, min_length=1, max_length=64)

    @model_validator(mode="after")
    def validate_limits(self) -> Self:
        if self.type != "number" and (self.min is not None or self.max is not None):
            raise ValueError("Границы допустимы только для числа")
        if self.min is not None and self.max is not None and self.min > self.max:
            raise ValueError("Некорректный диапазон")
        if (self.type == "select") != (self.options is not None):
            raise ValueError("Для списка нужны варианты")
        if self.options and len({item.value for item in self.options}) != len(self.options):
            raise ValueError("Повтор вариантов")
        if self.options and not all(item.value.isprintable() for item in self.options):
            raise ValueError("Некорректное значение варианта")
        if self.type in {"select", "number"}:
            if self.max_length is not None:
                raise ValueError("Ограничение длины допустимо только для текста")
        elif self.max_length is None:
            self.max_length = 256
        return self

    def validate_value(self, value: object) -> str | int | float:
        if self.type == "number":
            if not _finite_number(value):
                raise ValueError("Введите число")
            if (self.min is not None and value < self.min) or (self.max is not None and value > self.max):
                raise ValueError("Число вне допустимого диапазона")
            return value
        if not isinstance(value, str) or not (value := value.strip()) or not value.isprintable():
            raise ValueError("Некорректное значение поля")
        if self.max_length and len(value) > self.max_length:
            raise ValueError("Слишком длинное значение поля")
        if self.type == "select" and value not in {option.value for option in self.options}:
            raise ValueError("Недопустимый вариант")
        if self.type == "email" and not re.fullmatch(r"[^\s@]+@[^\s@.]+(?:\.[^\s@.]+)+", value):
            raise ValueError("Некорректная электронная почта")
        if self.type == "tel" and (
            not re.fullmatch(r"\+?[0-9 ()-]+", value) or not 7 <= sum(c.isdigit() for c in value) <= 15
        ):
            raise ValueError("Некорректный номер телефона")
        return value


def _finite_number(value: object) -> TypeGuard[int | float]:
    try:
        return type(value) in (int, float) and isfinite(value)
    except OverflowError:
        return False


class WebPaymentMethod(_Contract):
    id: str
    enabled: bool
    create: Callable
    reconcile: Callable | None = None
    label: _Label
    hint: _Hint | None = None
    flows: list[str] = Field(default_factory=lambda: list(_FLOWS), min_length=1, max_length=len(_FLOWS))
    min_amount: float | None = Field(default=None, gt=0)
    max_amount: float | None = Field(default=None, gt=0)
    whole_rubles_only: bool = False
    continuation: Literal["external", "redirect", "telegram_invoice"] = "external"
    fields: list[_Field] = Field(default_factory=list, max_length=20)
    consents: list[_Consent] = Field(default_factory=list, max_length=12)

    @model_validator(mode="after")
    def validate_contract(self) -> Self:
        for callback, arguments in ((self.create, 8), (self.reconcile, 1)):
            if callback is None:
                continue
            if not inspect.iscoroutinefunction(callback):
                raise ValueError("Требуется асинхронный обработчик")
            try:
                inspect.signature(callback).bind(*([None] * arguments))
            except (TypeError, ValueError):
                raise ValueError("Неверная сигнатура обработчика оплаты") from None
        if set(self.flows).difference(_FLOWS) or len(set(self.flows)) != len(self.flows):
            raise ValueError("Некорректный список сценариев")
        if self.min_amount is not None and self.max_amount is not None and self.min_amount > self.max_amount:
            raise ValueError("Некорректные лимиты оплаты")
        keys = [item.key for item in (*self.fields, *self.consents)]
        if len(set(keys)) != len(keys) or {"constructor", "prototype"}.intersection(keys):
            raise ValueError("Некорректные ключи формы")
        return self

    def public(self) -> dict:
        """Возвращает только публичные параметры кассы и ревизию формы."""
        data = self.model_dump(mode="json", exclude={"create", "reconcile", "enabled"}, exclude_none=True)
        canonical = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        data["revision"] = hashlib.sha256(canonical.encode()).hexdigest()
        return data

    def available(self, flow: str | None, amount: int | float | None) -> bool:
        if not self.enabled or (flow is not None and flow not in self.flows):
            return False
        if amount is None:
            return True
        return (
            _finite_number(amount)
            and 0 < amount <= (2**53 - 1) / 100
            and Decimal(str(amount)).as_tuple().exponent >= -2
            and (not self.whole_rubles_only or amount % 1 == 0)
            and (self.min_amount is None or amount >= self.min_amount)
            and (self.max_amount is None or amount <= self.max_amount)
        )

    def validate_input(self, data: dict | None) -> dict:
        """Проверяет ревизию, перечень полей и явные согласия клиента."""
        if not isinstance(data, dict) or set(data) != {"revision", "fields", "consents"}:
            raise ValueError("Заполните форму способа оплаты")
        if data["revision"] != self.public()["revision"]:
            raise ValueError("Условия оплаты изменились. Обновите форму.")
        values, consents = data["fields"], data["consents"]
        if not isinstance(values, dict) or set(values).difference(field.key for field in self.fields):
            raise ValueError("Некорректные поля формы оплаты")
        if not isinstance(consents, dict) or set(consents).difference(item.key for item in self.consents):
            raise ValueError("Некорректные согласия формы оплаты")
        if any(type(value) is not bool for value in consents.values()):
            raise ValueError("Некорректное значение согласия")
        if any(item.required and consents.get(item.key) is not True for item in self.consents):
            raise ValueError("Подтвердите обязательные согласия")
        fields = {}
        for field in self.fields:
            if field.key in values:
                fields[field.key] = field.validate_value(values[field.key])
            elif field.required:
                raise ValueError("Заполните обязательные поля")
        return {"revision": data["revision"], "fields": fields, "consents": dict(consents)}


def _legacy_ids() -> set[str]:
    from services.payments.payment_links import registered_payment_ids

    return {
        *PROVIDERS_BASE,
        *get_web_link_provider_ids(),
        *registered_payment_ids(),
        "YOOKASSA_AUTOPAY_WEB",
        *(name.upper() for name in PAYMENT_SYSTEMS_EXCLUDED),
    }


async def _discover(legacy: Iterable[str] | None = None) -> dict[str, WebPaymentMethod]:
    """Читает действующие регистрации без хранения функций между запросами."""
    declarations = await run_hooks("payment_web_methods")
    if not declarations:
        return {}
    if legacy is None:
        from core.settings.payments_config import PAYMENTS_CONFIG

        legacy = await get_providers_with_hooks(dict(PAYMENTS_CONFIG or {}))
    reserved = _legacy_ids().union(str(name).upper() for name in legacy)
    reserved.update({canonical_payment_provider(name).upper() for name in reserved})
    found = {}
    seen = set()
    for group in declarations:
        if not isinstance(group, dict):
            continue
        for name, spec in group.items():
            if (
                not isinstance(name, str)
                or not _PROVIDER_ID.fullmatch(name)
                or name in reserved
                or canonical_payment_provider(name) != name.lower()
            ):
                continue
            if name in seen:
                found.pop(name, None)
                continue
            seen.add(name)
            if not isinstance(spec, dict) or "id" in spec:
                continue
            try:
                found[name] = WebPaymentMethod.model_validate({"id": name, **spec})
            except ValueError:
                logger.warning("[Payments] Некорректное описание веб-кассы {}", name)
    return found


async def web_methods(
    legacy: Iterable[str] | None = None, *, flow: str | None = None, amount_rub: int | float | None = None
) -> list[dict]:
    """Возвращает публичные формы доступных способов оплаты."""
    methods = await _discover(legacy)
    return [method.public() for method in methods.values() if method.available(flow, amount_rub)]


async def resolve_web_method(
    provider_id: str, provider_input: dict | None, *, flow: str, amount_rub: int | float, currency: str
) -> tuple[WebPaymentMethod, dict]:
    """Заново проверяет актуальность формы перед обращением к кассе."""
    method = (await _discover()).get(provider_id.strip().upper())
    if method is None or currency.upper() != "RUB" or not method.available(flow, amount_rub):
        raise ValueError("Способ оплаты недоступен для этого заказа")
    return method, method.validate_input(provider_input)


async def validate_provider_input(
    provider_id: str, provider_input: dict | None, *, flow: str, amount_rub: int | float, currency: str = "RUB"
) -> None:
    """Проверяет новую форму, сохраняя прежний контракт обычных касс."""
    if provider_input is None:
        if provider_id.strip().upper() in _legacy_ids():
            return
        if provider_id.strip().upper() not in await _discover():
            return
        raise ValueError("Заполните форму способа оплаты")
    await resolve_web_method(provider_id, provider_input, flow=flow, amount_rub=amount_rub, currency=currency)


async def issue_web_payment(
    method: WebPaymentMethod,
    session: AsyncSession,
    owner: UserId,
    amount: float,
    currency: str,
    success_url: str | None,
    failure_url: str | None,
    metadata: dict,
    provider_input: dict,
) -> tuple[str, str]:
    """Вызывает кассу и регистрирует счёт с серверным снимком заказа."""
    marker = {"id": method.id, "revision": provider_input["revision"], "invoice": uuid.uuid4().hex}
    metadata[WEB_PAYMENT_METHOD] = marker
    result = await method.create(
        session, owner, amount, currency, success_url, failure_url, deepcopy(metadata), provider_input
    )
    if not isinstance(result, tuple) or len(result) != 2:
        raise ValueError("Неверный ответ кассы")
    url, payment_id = result
    _validate_https(url)
    if method.continuation == "telegram_invoice" and not re.fullmatch(
        r"https://t\.me/(?:\$|invoice/)[a-zA-Z0-9_-]+", url
    ):
        raise ValueError("Некорректная ссылка Telegram")
    if not isinstance(payment_id, str) or not _PAYMENT_ID.fullmatch(payment_id):
        raise ValueError("Некорректный номер счёта")
    await register_pending_payment(payment_id, owner, amount, method.id.lower(), currency=currency, metadata=metadata)
    saved = await get_payment_from_db_by_payment_id(session, payment_id)
    if not saved or (saved.get("metadata") or {}).get(WEB_PAYMENT_METHOD) != marker:
        raise ValueError("Касса вернула занятый номер счёта")
    return url, payment_id


def _matches_marker(metadata: dict | None, provider_id: str) -> bool:
    marker = metadata.get(WEB_PAYMENT_METHOD) if isinstance(metadata, dict) else None
    return (
        isinstance(marker, dict)
        and bool(_PROVIDER_ID.fullmatch(str(marker.get("id") or "")))
        and marker["id"] == provider_id
        and bool(re.fullmatch(r"[a-f0-9]{64}", str(marker.get("revision") or "")))
        and bool(re.fullmatch(r"[a-f0-9]{32}", str(marker.get("invoice") or "")))
    )


def is_web_method_payment(payment: dict) -> bool:
    """Определяет счёт, выпущенный через серверный контракт веб-кассы."""
    return _matches_marker(payment.get("metadata"), str(payment.get("payment_system") or "").upper())


async def apply_web_payment(
    provider_id: str, payment_id: str, *, status: Literal["success", "cancelled"], amount: int | float, currency: str
) -> bool:
    """Проводит проверенное кассой уведомление по зарегистрированному счёту."""
    from services.payments.pipeline import ParsedPayment, process_cancelled_payment, process_success_payment

    if (
        not isinstance(provider_id, str)
        or not _PROVIDER_ID.fullmatch(provider_id)
        or not isinstance(payment_id, str)
        or not _PAYMENT_ID.fullmatch(payment_id)
        or status not in ("success", "cancelled")
        or currency != "RUB"
        or not _finite_number(amount)
        or amount <= 0
    ):
        return False

    def matches_invoice(row: Payment | None) -> bool:
        """Проверяет получателя, реквизиты и статус под блокировкой платежа."""
        return (
            row is not None
            and row.user_id is not None
            and row.payment_system == provider_id.lower()
            and row.currency == currency
            and row.amount == amount
            and row.status in {"pending", status}
            and _matches_marker(row.metadata_, provider_id)
            and not row.metadata_.get("owner_deleted")
        )

    parsed = ParsedPayment(payment_id=payment_id, tg_id=None, amount=amount, currency=currency)
    process = process_success_payment if status == "success" else process_cancelled_payment
    result = await process(provider_id.lower(), parsed, invoice_guard=matches_invoice)
    return result.ok


async def reconcile_web_payment(payment: dict) -> str:
    """Сверяет ранее созданный счёт и принимает только сохранённый результат."""
    if not is_web_method_payment(payment) or payment.get("status") != "pending" or payment.get("user_id") is None:
        return ""
    marker = payment["metadata"][WEB_PAYMENT_METHOD]
    method = (await _discover()).get(marker["id"])
    if method is None or method.reconcile is None:
        return ""
    try:
        await method.reconcile(payment["payment_id"])
    except Exception as exc:
        logger.warning("[Payments] Ошибка сверки счёта {} ({})", method.id, type(exc).__name__)
        return ""
    async with async_session_maker() as session:
        current = await get_payment_from_db_by_payment_id(session, payment["payment_id"])
    if (
        not current
        or current.get("user_id") != payment["user_id"]
        or current.get("payment_system") != payment["payment_system"]
        or (current.get("metadata") or {}).get(WEB_PAYMENT_METHOD) != marker
    ):
        return ""
    return {"success": "success", "cancelled": "canceled"}.get(current.get("status"), "")
