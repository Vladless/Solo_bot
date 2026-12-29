from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    PrimaryKeyConstraint,
    String,
)

from database.timestamps import utc_now_naive

from ._base import Base, DictLikeMixin


class IdentityNotifPref(DictLikeMixin, Base):
    """Пользовательские настройки каналов доставки уведомлений."""

    __tablename__ = "identity_notif_prefs"

    identity_id = Column(
        String(36),
        ForeignKey("identities.id", ondelete="CASCADE"),
        nullable=False,
    )
    channel = Column(String(32), nullable=False)
    enabled = Column(Boolean, nullable=False, default=True)
    updated_at = Column(DateTime, default=utc_now_naive, onupdate=utc_now_naive, nullable=False)

    __table_args__ = (PrimaryKeyConstraint("identity_id", "channel"),)
