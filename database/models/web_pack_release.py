from sqlalchemy import Column, DateTime, String
from sqlalchemy.dialects.postgresql import JSONB

from ._base import Base, DictLikeMixin


class WebPackRelease(DictLikeMixin, Base):
    """Закрытый снимок дизайна и настроек для предыдущей сборки набора."""

    __tablename__ = "web_pack_releases"

    pack_id = Column(String(64), primary_key=True)
    marker = Column(String(64), nullable=False)
    taken_at = Column(DateTime(timezone=True), nullable=False)
    snapshot = Column(JSONB, nullable=False)
