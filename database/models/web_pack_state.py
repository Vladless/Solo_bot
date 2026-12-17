from sqlalchemy import Column, ForeignKey, String
from sqlalchemy.dialects.postgresql import JSONB

from ._base import Base, DictLikeMixin


class WebPackState(DictLikeMixin, Base):
    """Личные данные модели набора и резервное значение для отката."""

    __tablename__ = "web_pack_states"

    identity_id = Column(String(36), ForeignKey("identities.id", ondelete="CASCADE"), primary_key=True)
    pack_id = Column(String(64), primary_key=True)
    model = Column(String(64), primary_key=True)
    revision = Column(String(32), nullable=False)
    snapshots = Column(JSONB, nullable=False)
