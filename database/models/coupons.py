from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    String,
    text as sql_text,
)

from database.timestamps import utc_now_naive

from ._base import Base, DictLikeMixin


class Coupon(DictLikeMixin, Base):
    __tablename__ = "coupons"

    id = Column(Integer, primary_key=True)
    code = Column(String, unique=True)
    amount = Column(Integer)
    usage_limit = Column(Integer)
    usage_count = Column(Integer, default=0)
    is_used = Column(Boolean, default=False)
    days = Column(Integer, nullable=True)
    new_users_only = Column(Boolean, nullable=False, server_default=sql_text("false"))

    percent = Column(Integer, nullable=True)
    tariff_ids = Column(JSON(none_as_null=True), nullable=True)
    max_discount_amount = Column(Integer, nullable=True)
    min_order_amount = Column(Integer, nullable=True)


class CouponUsage(DictLikeMixin, Base):
    __tablename__ = "coupon_usages"

    coupon_id = Column(Integer, ForeignKey("coupons.id", ondelete="CASCADE"), primary_key=True)
    user_id = Column(BigInteger, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    tg_id = Column(BigInteger, nullable=True, index=True)
    used_at = Column(DateTime, default=utc_now_naive)


class ArchivedCouponUsage(DictLikeMixin, Base):
    __tablename__ = "archived_coupon_usages"

    id = Column(Integer, primary_key=True)
    user_id = Column(BigInteger, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    coupon_id = Column(Integer, nullable=False)
    code = Column(String)
    amount = Column(Integer)
    days = Column(Integer)
    percent = Column(Integer)
    used_at = Column(DateTime)


class CouponHold(DictLikeMixin, Base):
    __tablename__ = "coupon_holds"

    user_id = Column(BigInteger, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    coupon_id = Column(Integer, ForeignKey("coupons.id", ondelete="CASCADE"), nullable=False, index=True)
    created_at = Column(DateTime, default=utc_now_naive)
