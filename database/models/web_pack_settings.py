from sqlalchemy import Column, ForeignKey, Integer, String
from sqlalchemy.dialects.postgresql import JSONB

from ._base import Base, DictLikeMixin


class WebPackOption(DictLikeMixin, Base):
    """Общие настройки установленного набора с историей версий схемы."""

    __tablename__ = "web_pack_options"

    pack_id = Column(String(64), primary_key=True)
    schema_version = Column(Integer, primary_key=True)
    revision = Column(String(36), nullable=False)
    overrides = Column(JSONB, nullable=False)


class WebPackPreference(DictLikeMixin, Base):
    """Настройки владельца учётной записи, недоступные в публичной теме."""

    __tablename__ = "web_pack_preferences"

    identity_id = Column(String(36), ForeignKey("identities.id", ondelete="CASCADE"), primary_key=True)
    pack_id = Column(String(64), primary_key=True)
    schema_version = Column(Integer, primary_key=True)
    revision = Column(String(36), nullable=False)
    overrides = Column(JSONB, nullable=False)
