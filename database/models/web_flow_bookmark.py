from sqlalchemy import CheckConstraint, Column, DateTime, ForeignKey, Index, String
from sqlalchemy.dialects.postgresql import JSONB

from ._base import Base, DictLikeMixin


class WebFlowBookmark(DictLikeMixin, Base):
    """Сохранённый шаг сценария пользователя и ревизия последнего изменения."""

    __tablename__ = "web_flow_bookmarks"

    identity_id = Column(String(36), ForeignKey("identities.id", ondelete="CASCADE"), primary_key=True)
    pack_id = Column(String(64), primary_key=True)
    flow_id = Column(String(64), ForeignKey("web_flows.id", ondelete="CASCADE"), primary_key=True, index=True)
    fingerprint = Column(String(64), nullable=False)
    revision = Column(String(32), nullable=False)
    value = Column(JSONB(none_as_null=True))
    expires_at = Column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint("(value IS NULL) = (expires_at IS NULL)", name="ck_web_flow_bookmarks_expiration"),
        Index("ix_web_flow_bookmarks_expiration", expires_at, postgresql_where=expires_at.is_not(None)),
    )
