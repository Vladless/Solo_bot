from datetime import UTC, datetime

from sqlalchemy import BigInteger, Column, DateTime, ForeignKey, Integer, String
from sqlalchemy.dialects.postgresql import JSONB

from ._base import Base, DictLikeMixin


class WebOperation(DictLikeMixin, Base):
    """Результат одной команды пользователя, включая ожидание внешней оплаты."""

    __tablename__ = "web_operations"

    identity_id = Column(String(36), ForeignKey("identities.id", ondelete="CASCADE"), primary_key=True)
    operation_id = Column(String(96), primary_key=True)
    user_id = Column(BigInteger, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    kind = Column(String(48), nullable=False)
    target = Column(String, nullable=False)
    request_hash = Column(String(64), nullable=False)
    status = Column(String(24), nullable=False)
    payment_status = Column(String(32))
    result = Column(JSONB)
    error_status = Column(Integer)
    error_detail = Column(JSONB)
    updated_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC))
