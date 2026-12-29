import uuid

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Column,
    DateTime,
    String,
    text as sql_text,
)

from core.client_origin import signup_invites as current_signup_invites
from database.timestamps import utc_now_naive

from ._base import Base, DictLikeMixin


class Identity(DictLikeMixin, Base):
    """Слой идентификации: к одному identity можно привязать email и/или Telegram (tg_id)."""

    __tablename__ = "identities"

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    email = Column(String(255), unique=True, nullable=True, index=True)
    tg_id = Column(BigInteger, unique=True, nullable=True, index=True)
    display_name = Column(String(128), nullable=True)
    username = Column(String(64), nullable=True)
    avatar_url = Column(String(1024), nullable=True)
    google_sub = Column(String(64), unique=True, nullable=True, index=True)
    yandex_sub = Column(String(64), unique=True, nullable=True, index=True)
    api_token_hash = Column(String(64), nullable=True, index=True)
    token_issued_at = Column(DateTime, nullable=True)
    password_hash = Column(String(64), nullable=True)
    email_verified = Column(Boolean, nullable=False, server_default=sql_text("false"))
    is_admin = Column(Boolean, nullable=False, server_default=sql_text("false"))
    onboarding_completed_at = Column(DateTime, nullable=True)
    onboarding_stage = Column(String(32), nullable=True)
    signup_invites = Column(JSON(none_as_null=True), nullable=True, default=current_signup_invites)
    signup_origin = Column(String(16), nullable=True)
    created_at = Column(DateTime, default=utc_now_naive)
    updated_at = Column(DateTime, default=utc_now_naive, onupdate=utc_now_naive)

    @property
    def onboarding_completed(self) -> bool:
        return self.onboarding_completed_at is not None

    @property
    def password_set(self) -> bool:
        return bool(self.password_hash)
