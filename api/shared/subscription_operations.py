from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from api.depends import get_session, verify_identity_token, verify_session_identity
from api.shared.billing_actor import resolve_billing_user_id
from api.shared.operation_headers import IdempotencyKey
from api.v2.schemas.web_public import (
    AccountKeyApplyAddonsResponse,
    AccountKeyRenewResponse,
    TariffPurchaseResponse,
    WebPaymentInput,
)
from database.access.resolution import UserId
from database.models import Identity, WebOperation
from database.users import get_billing_user_id_for_identity
from database.web_operations import get_operation, reserve_operation, transition_operation
from services.payments.payment_links import PaymentLinkRequest, PaymentLinkResult


_REVIEW_AFTER = timedelta(minutes=5)


def default_quoted_provider(preferred: str, providers: list[str], legacy_ids: Iterable[str]) -> str:
    """Выбирает за клиента только кассу, которая не требует новой формы."""
    available = set(legacy_ids).intersection(providers)
    if preferred in available:
        return preferred
    return next((name for name in providers if name in available), "")


def check_provider_selection(body: WebPaymentInput | None, amount_rub: int | float) -> None:
    """Запрещает применить данные формы к другой кассе или оплате с баланса."""
    if body is None or body.provider_input is None:
        return
    if not (body.provider_id or "").strip():
        raise HTTPException(400, detail="Выберите способ оплаты")
    if amount_rub <= 0:
        raise HTTPException(400, detail="Доплата не требуется. Обновите расчёт.")
    if body.model_dump(
        exclude_defaults=True,
        include={
            "payhot_customer_phone",
            "payhot_method",
            "autopay_consent",
            "autopay_accepted_amount",
            "autopay_accepted_gross_amount",
            "autopay_accepted_period_days",
        },
    ):
        raise HTTPException(400, detail="Проверьте параметры выбранного способа оплаты")


async def check_invoice_input(invoice: PaymentLinkRequest) -> None:
    """Проверяет форму кассы до сохранения корзины и создания счёта."""
    from services.payments.limits import payment_limit_error
    from services.payments.web_methods import validate_provider_input

    error = payment_limit_error(invoice.provider_id.strip().upper(), invoice.amount, currency=invoice.currency)
    if error:
        raise HTTPException(400, detail=error)

    try:
        await validate_provider_input(
            invoice.provider_id.strip().upper(),
            invoice.provider_input,
            flow=str((invoice.metadata or {}).get("payment_flow") or "balance_topup").strip().lower(),
            amount_rub=invoice.amount,
            currency=invoice.currency,
        )
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)) from None


def check_invoice_confirmation(result: PaymentLinkResult, review_message: str | None = None) -> None:
    """Направляет операцию на сверку, если касса могла создать счёт без подтверждения."""
    if getattr(result, "uncertain", False) or (result.success and not (result.payment_url and result.payment_id)):
        message = (
            review_message or "Не удалось подтвердить создание счёта. Не повторяйте оплату, обратитесь в поддержку."
        )
        raise HTTPException(500, detail=message)


async def verify_submission_identity(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    idempotency_key: IdempotencyKey = None,
) -> Identity:
    """Проверяет сессию до чтения операции без блокировки профиля при повторе."""
    if idempotency_key:
        return await verify_session_identity(request, session)
    return await verify_identity_token(request, session)


async def submission_owner(request: Request, identity: Identity, session: AsyncSession) -> UserId:
    """Находит уже привязанный счёт без блокировки, при первом обращении создаёт его."""
    owner = await get_billing_user_id_for_identity(session, identity.id)
    if owner is not None:
        return owner
    return await resolve_billing_user_id(request, identity, session)


async def web_payment_providers(
    config: dict, web_ids: Iterable[str], *, amount_rub: int | float | None = None, flow: str | None = None
) -> list[str]:
    """Отбирает включённые кассы веба с учётом подключённых модулей."""
    from core.settings.payhot_autopay_config import is_payhot_autopay_enabled
    from services.payments.limits import payment_limit_error
    from services.payments.providers import get_providers_with_hooks
    from services.payments.web_methods import web_methods

    providers = await get_providers_with_hooks(dict(config or {}))
    web_links = set(web_ids)
    available = [
        name
        for name, cfg in providers.items()
        if name in web_links
        and not payment_limit_error(name, amount_rub)
        and not (amount_rub and amount_rub % 1 and cfg.get("whole_rubles_only"))
        and (is_payhot_autopay_enabled() if name == "PAYHOT_AUTOPAY" else cfg.get("enabled"))
    ]
    methods = await web_methods(providers, flow=flow, amount_rub=amount_rub)
    return available + [method["id"] for method in methods]


@dataclass(frozen=True)
class PaymentOperation[Result: BaseModel]:
    """Общие правила подтверждения, повторов и сверки оплаты."""

    kind: str
    code: str
    bucket: str
    result_type: type[Result]
    receipt: Callable[[AsyncSession, WebOperation, str], Awaitable[dict | None]] | None
    messages: dict[str, str]
    receipt_matches: Callable[[Result, dict], bool] | None = None

    def _matches_receipt(self, invoice: Result, receipt: dict) -> bool:
        return self.receipt_matches is not None and self.receipt_matches(invoice, receipt)

    @staticmethod
    def _declined(result: dict | None) -> bool:
        return bool(result and (result.get("requires_tariff_selection") or result.get("success") is False))

    def _replay(self, record: WebOperation | None, user_id: int, request_hash: str) -> Result:
        """Повторяет ответ только для тех же условий и владельца."""
        if (
            record is None
            or record.user_id != user_id
            or record.kind != self.kind
            or record.request_hash != request_hash
        ):
            raise HTTPException(
                409,
                detail={
                    "code": "idempotency_conflict",
                    "message": "Этот ключ операции уже использован для другого запроса",
                },
            )
        if record.error_status:
            raise HTTPException(record.error_status, detail=record.error_detail)
        if record.status in {"processing", "paid", "review"}:
            raise HTTPException(
                409,
                detail={
                    "code": f"{self.code}_in_progress",
                    "operation_id": record.operation_id,
                    "message": self.messages[record.status],
                },
            )
        if record.status in {"failed", "cancelled"} and not self._declined(record.result):
            raise HTTPException(409, detail={"code": f"{self.code}_closed", "message": self.messages[record.status]})
        return self.result_type.model_validate(record.result)

    async def run(
        self,
        session: AsyncSession,
        request: Request,
        identity_id: str,
        user_id: int,
        operation_id: str,
        target: str,
        digest: str,
        execute: Callable[[], Awaitable[Result]],
    ) -> Result:
        """Резервирует выполнение до списания или обращения к кассе."""
        from api.ratelimit import enforce_rate_limit

        existing = await get_operation(session, identity_id, operation_id)
        if existing is not None:
            return self._replay(existing, user_id, digest)
        await enforce_rate_limit(request, session, bucket=self.bucket, max_per_window=10, window_sec=60)
        if not await reserve_operation(session, identity_id, operation_id, user_id, self.kind, target, digest):
            return self._replay(await get_operation(session, identity_id, operation_id), user_id, digest)
        try:
            result = (await execute()).model_copy(update={"operation_id": operation_id})
            payload = result.model_dump(mode="json")
            status = "payment_required" if payload.get("payment_required") else "succeeded"
            if self._declined(payload):
                status = "failed"
            await transition_operation(
                session,
                identity_id,
                operation_id,
                "processing",
                status,
                payment_status="pending" if status == "payment_required" else None,
                result=payload,
            )
            await session.commit()
            return result
        except Exception as error:
            await session.rollback()
            if isinstance(error, HTTPException) and error.status_code != 500:
                await transition_operation(
                    session,
                    identity_id,
                    operation_id,
                    "processing",
                    "failed",
                    error_status=error.status_code,
                    error_detail=error.detail,
                )
            else:
                await transition_operation(session, identity_id, operation_id, "processing", "review")
            await session.commit()
            raise

    async def _check_invoice(self, session: AsyncSession, identity, record: WebOperation) -> None:
        """Сверяет оплату и фактическую выдачу по одному счёту."""
        from api.v2.routes.payment_links import get_link_status

        if self.receipt is None:
            return
        invoice = self.result_type.model_validate(record.result)
        payment_id = record.result["payment_id"]
        elapsed = datetime.now(UTC) - record.updated_at.replace(tzinfo=UTC)
        try:
            payment = await get_link_status(payment_id, session=session, identity=identity)
        except HTTPException as error:
            if error.status_code != 404:
                raise
            if elapsed >= _REVIEW_AFTER and record.status != "review":
                await transition_operation(
                    session,
                    record.identity_id,
                    record.operation_id,
                    record.status,
                    "review",
                    payment_status=record.payment_status,
                )
            return

        result = None
        if payment.paid:
            receipt = await self.receipt(session, record, payment_id)
            if receipt and not self._matches_receipt(invoice, receipt):
                status = "review"
            elif receipt:
                status = "succeeded"
                result = invoice.model_dump(mode="json")
                result.update(receipt)
                result.update(
                    payment_required=False, payment_url=None, required_amount_rub=0, message=self.messages[status]
                )
            elif record.status == "review" or (record.status == "paid" and elapsed >= _REVIEW_AFTER):
                status = "review"
            else:
                status = "paid"
        elif payment.completed:
            status = "cancelled" if payment.status == "cancelled" else "failed"
        else:
            return
        if status != record.status:
            await transition_operation(
                session,
                record.identity_id,
                record.operation_id,
                record.status,
                status,
                payment_status=payment.status,
                result=result,
            )

    async def read(
        self,
        session: AsyncSession,
        identity,
        operation_id: str,
        *,
        target: str | None = None,
    ) -> tuple[str, dict]:
        """Читает состояние только для владельца и нужного вида операции."""
        identity_id = identity.id
        user_id = await get_billing_user_id_for_identity(session, identity_id, identity.tg_id)

        async def owned_operation() -> WebOperation:
            record = await get_operation(session, identity_id, operation_id)
            if (
                record is None
                or record.user_id != user_id
                or record.kind != self.kind
                or (target is not None and record.target != target)
            ):
                raise HTTPException(404, detail="Операция не найдена")
            return record

        record = await owned_operation()
        if record.status in {"payment_required", "paid", "review"} and (record.result or {}).get("payment_id"):
            await self._check_invoice(session, identity, record)
            record = await owned_operation()
        status = record.status
        if status == "processing" and datetime.now(UTC) - record.updated_at.replace(tzinfo=UTC) >= _REVIEW_AFTER:
            status = "review"
        detail = record.error_detail
        message = detail.get("message") if isinstance(detail, dict) else detail
        result = record.result
        if result and (self._declined(result) or (self.receipt is None and status == "succeeded")):
            message = result.get("message")
        message = message or self.messages[status]
        if result and status != "payment_required":
            result = {**result, "payment_url": None, "payment_required": False, "message": message}
        return record.target, {
            "operation_id": operation_id,
            "status": status,
            "payment_status": record.payment_status,
            "result": result,
            "message": message,
        }


class SubscriptionOperation[Result: (AccountKeyRenewResponse, TariffPurchaseResponse, AccountKeyApplyAddonsResponse)](
    PaymentOperation[Result]
):
    """Проверяет выдачу подписки по оплаченному тарифу."""

    def _matches_receipt(self, invoice: Result, receipt: dict) -> bool:
        return (
            bool(receipt.get("client_id"))
            and receipt["tariff_id"] == invoice.tariff_id
            and receipt["charged_rub"] == invoice.final_price_rub
            and (self.receipt_matches is None or self.receipt_matches(invoice, receipt))
        )
