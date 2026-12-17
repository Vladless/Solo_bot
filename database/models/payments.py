from datetime import UTC, datetime

from sqlalchemy import BigInteger, Column, DateTime, Float, ForeignKey, Index, Integer, Numeric, String
from sqlalchemy.dialects.postgresql import JSONB

from database.timestamps import utc_now_naive

from ._base import Base, DictLikeMixin


class Payment(DictLikeMixin, Base):
    __tablename__ = "payments"
    __table_args__ = (
        Index("ix_payments_status_created", "status", "created_at"),
        Index("ix_payments_created", "created_at"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(BigInteger, ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True)
    tg_id = Column(BigInteger, nullable=True, index=True)
    amount = Column(Float)
    payment_system = Column(String)
    status = Column(String)
    created_at = Column(DateTime, default=utc_now_naive)
    original_amount = Column(Numeric(18, 8), nullable=True)
    currency = Column(String(10), nullable=False, server_default="RUB")
    payment_id = Column(String(128), nullable=True, index=True)
    metadata_ = Column("metadata", JSONB, nullable=True)


class PaymentOperationReceipt(DictLikeMixin, Base):
    __tablename__ = "payment_operation_receipts"

    provider = Column(String(32), primary_key=True)
    operation_id = Column(String(128), primary_key=True)
    invoice_payment_id = Column(Integer, ForeignKey("payments.id", ondelete="CASCADE"), nullable=False, index=True)
    payment_record_id = Column(Integer, ForeignKey("payments.id", ondelete="SET NULL"), nullable=True, index=True)
    invoice_label = Column(String(128), nullable=False)
    amount_received = Column(Numeric(18, 2), nullable=False)
    amount_withdrawn = Column(Numeric(18, 2), nullable=False)
    credited_amount = Column(Numeric(18, 2), nullable=False)
    currency = Column(String(10), nullable=False)
    operation_at = Column(DateTime(timezone=True), nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC))


class BalanceTopUpReceipt(DictLikeMixin, Base):
    """Фиксирует сумму и остаток сразу после зачисления по счёту."""

    __tablename__ = "balance_topup_receipts"

    invoice_payment_id = Column(Integer, ForeignKey("payments.id", ondelete="CASCADE"), primary_key=True)
    user_id = Column(BigInteger, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    operation_id = Column(String(96), nullable=False)
    provider_id = Column(String, nullable=False)
    credited_rub = Column(Numeric(18, 2), nullable=False)
    balance_rub = Column(Float, nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC))


class GiftReceipt(DictLikeMixin, Base):
    """Фиксирует выдачу подарка, списание и кэшбэк по оплаченному счёту."""

    __tablename__ = "gift_receipts"
    __table_args__ = (Index("uq_gift_receipts_user_operation", "user_id", "operation_id", unique=True),)

    invoice_payment_id = Column(Integer, ForeignKey("payments.id", ondelete="CASCADE"), primary_key=True)
    user_id = Column(BigInteger, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    operation_id = Column(String(96), nullable=False)
    gift_id = Column(String, nullable=False, unique=True)
    tariff_id = Column(Integer, nullable=False)
    price_charged = Column(Integer, nullable=False)
    balance_rub = Column(Float, nullable=False)
    details = Column(JSONB, nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC))


class RenewalReceipt(DictLikeMixin, Base):
    """Фиксирует продление, выполненное при зачислении конкретного счёта."""

    __tablename__ = "renewal_receipts"

    invoice_payment_id = Column(Integer, ForeignKey("payments.id", ondelete="CASCADE"), primary_key=True)
    user_id = Column(BigInteger, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    original_client_id = Column(String, nullable=False)
    client_id = Column(String, nullable=False)
    tariff_id = Column(Integer, nullable=False)
    charged_rub = Column(Integer, nullable=False)
    base_price_rub = Column(Integer, nullable=False)
    balance_rub = Column(Float, nullable=False)
    new_expiry_time = Column(BigInteger, nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC))


class PurchaseReceipt(DictLikeMixin, Base):
    """Фиксирует выдачу новой платной подписки по конкретному счёту."""

    __tablename__ = "purchase_receipts"

    invoice_payment_id = Column(Integer, ForeignKey("payments.id", ondelete="CASCADE"), primary_key=True)
    user_id = Column(BigInteger, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    client_id = Column(String, nullable=False)
    tariff_id = Column(Integer, nullable=False)
    charged_rub = Column(Integer, nullable=False)
    balance_rub = Column(Float, nullable=False)
    new_expiry_time = Column(BigInteger, nullable=False)
    request_hash = Column(String(64))
    created_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC))


class AddonsReceipt(DictLikeMixin, Base):
    """Фиксирует применённые по счёту лимиты подписки."""

    __tablename__ = "addons_receipts"
    __table_args__ = (Index("uq_addons_receipts_user_operation", "user_id", "operation_id", unique=True),)

    invoice_payment_id = Column(Integer, ForeignKey("payments.id", ondelete="CASCADE"), primary_key=True)
    user_id = Column(BigInteger, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    operation_id = Column(String(96), nullable=False)
    client_id = Column(String, nullable=False)
    tariff_id = Column(Integer, nullable=False)
    charged_rub = Column(Integer, nullable=False)
    balance_rub = Column(Float, nullable=False)
    new_device_limit = Column(Integer, nullable=False)
    new_traffic_gb = Column(BigInteger, nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC))
