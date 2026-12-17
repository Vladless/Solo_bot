from datetime import UTC, datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Identity as SAIdentity,
    Integer,
    Numeric,
    String,
    Text,
    false,
)

from database.timestamps import utc_now_naive

from ._base import Base, DictLikeMixin


class User(DictLikeMixin, Base):
    __tablename__ = "users"

    id = Column(BigInteger, SAIdentity(always=False), primary_key=True)
    tg_id = Column(BigInteger, nullable=True, unique=True)
    identity_id = Column(
        String(36),
        ForeignKey("identities.id", ondelete="SET NULL", onupdate="CASCADE"),
        nullable=True,
        index=True,
    )
    username = Column(String)
    first_name = Column(String)
    last_name = Column(String)
    language_code = Column(String)
    is_bot = Column(Boolean, default=False)
    balance = Column(Float, default=0.0)
    trial = Column(Integer, default=0)
    preferred_currency = Column(String(10), nullable=False, server_default="RUB", index=True)
    source_code = Column(
        String,
        ForeignKey(
            "tracking_sources.code",
            ondelete="SET NULL",
            onupdate="CASCADE",
        ),
        nullable=True,
        index=True,
    )
    source_assigned_at = Column(DateTime, nullable=True)
    signup_invites = Column(JSON(none_as_null=True), nullable=True)
    source_on_signup = Column(Boolean, nullable=True)
    legal_accepted_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=utc_now_naive, index=True)
    updated_at = Column(DateTime, default=utc_now_naive)


class ManualBan(DictLikeMixin, Base):
    __tablename__ = "manual_bans"

    user_id = Column(BigInteger, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, primary_key=True)
    tg_id = Column(BigInteger, nullable=True, index=True)
    banned_at = Column(DateTime(timezone=True), default=lambda: datetime.now(UTC))
    reason = Column(Text)
    banned_by = Column(BigInteger)
    until = Column(DateTime(timezone=True), nullable=True)


class TemporaryData(DictLikeMixin, Base):
    __tablename__ = "temporary_data"

    user_id = Column(BigInteger, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, primary_key=True)
    tg_id = Column(BigInteger, nullable=True, index=True)
    state = Column(String)
    data = Column(JSON)
    updated_at = Column(DateTime, default=utc_now_naive)


class BlockedUser(DictLikeMixin, Base):
    __tablename__ = "blocked_users"

    user_id = Column(BigInteger, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, primary_key=True)
    tg_id = Column(BigInteger, nullable=True, index=True)


class TelegramChatStatus(DictLikeMixin, Base):
    __tablename__ = "telegram_chat_status"

    tg_id = Column(BigInteger, primary_key=True, nullable=False, autoincrement=False)
    is_blocked = Column(Boolean, nullable=False)
    observed_at = Column(DateTime(timezone=True), nullable=False)


class TrackingSource(DictLikeMixin, Base):
    __tablename__ = "tracking_sources"

    id = Column(Integer, primary_key=True)
    name = Column(String)
    code = Column(String, unique=True)
    type = Column(String)
    utm_source = Column(String(64))
    utm_medium = Column(String(64))
    utm_campaign = Column(String(64))
    utm_content = Column(String(64))
    utm_term = Column(String(64))
    bot_starts = Column(BigInteger, nullable=False, server_default="0")
    new_only = Column(Boolean, nullable=False, server_default=false())
    inviter_user_id = Column(
        BigInteger,
        ForeignKey("users.id", ondelete="SET NULL", use_alter=True, name="fk_tracking_source_inviter"),
        nullable=True,
        index=True,
    )
    created_by = Column(BigInteger)
    created_at = Column(DateTime, default=utc_now_naive)


class TrackingSourcePurchaseTotal(Base):
    __tablename__ = "tracking_source_purchase_totals"

    source_code = Column(String, ForeignKey("tracking_sources.code", ondelete="CASCADE"), primary_key=True)
    category = Column(String(32), primary_key=True)
    purchase_count = Column(BigInteger, nullable=False)
    amount_rub = Column(Numeric(18, 2), nullable=False)
