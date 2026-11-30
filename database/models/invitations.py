from datetime import UTC, datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    false,
    true,
)

from ._base import Base, DictLikeMixin


class InvitationEvent(DictLikeMixin, Base):
    __tablename__ = "invitation_events"
    __table_args__ = (
        UniqueConstraint("kind", "reference", "invitee_id", name="uq_invitation_event_recipient"),
        CheckConstraint("invitee_id <> inviter_id", name="ck_invitation_event_other_user"),
        Index("ix_invitation_events_invitee_date", "invitee_id", "occurred_at", "id"),
        Index("ix_invitation_events_source_date", "source_code", "occurred_at"),
    )

    id = Column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True)
    kind = Column(String(16), nullable=False)
    reference = Column(String, nullable=False)
    inviter_id = Column(BigInteger, ForeignKey("users.id", ondelete="SET NULL"), index=True)
    invitee_id = Column(BigInteger, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    source_code = Column(String)
    is_new = Column(Boolean)
    eligible = Column(Boolean, nullable=False, server_default=true())
    new_only = Column(Boolean, nullable=False, server_default=false())
    occurred_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC), index=True)


class InvitationContest(DictLikeMixin, Base):
    __tablename__ = "invitation_contests"
    __table_args__ = (CheckConstraint("ends_at IS NULL OR ends_at > starts_at", name="ck_invitation_contest_period"),)

    id = Column(Integer, primary_key=True)
    creation_key = Column(String(36), unique=True)
    cancelled_at = Column(DateTime(timezone=True))
    name = Column(String(120), nullable=False)
    starts_at = Column(DateTime(timezone=True), nullable=False, index=True)
    ends_at = Column(DateTime(timezone=True))
    kind = Column(String(16))
    source_code = Column(String(64))
    show_leaderboard = Column(Boolean, nullable=False, server_default=false())
