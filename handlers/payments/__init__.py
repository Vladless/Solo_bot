__all__ = (
    "router",
    "create_payment_link",
    "register_payment_creator",
    "PaymentLinkRequest",
    "PaymentLinkResult",
)

from aiogram import Router

from services.payments.payment_links import (
    PaymentLinkRequest,
    PaymentLinkResult,
    create_payment_link,
    register_payment_creator,
)
from services.payments.providers import get_providers
from settings.config import PROVIDERS_ENABLED

from .access import BalanceTopupMiddleware
from .autopay_management import router as autopay_management_router
from .cryptobot import router as cryptobot_router
from .fast_payment_flow import router as fast_payment_flow_router
from .freekassa.freekassa_pay import router as freekassa_router
from .gifts import router as gift_router
from .heleket import router as heleket_router
from .kassa2328 import router as kassa2328_router
from .kassai import router as kassai_router
from .kassai_autopay import router as kassai_autopay_router
from .overpay import router as overpay_router
from .overpay_autopay import router as overpay_autopay_router
from .paritypay import router as paritypay_router
from .pay import router as pay_router
from .payhot import router as payhot_router
from .payhot_autopay import router as payhot_autopay_router
from .payred import router as payred_router
from .platega import router as platega_router
from .robokassa import router as robokassa_router
from .stars import router as stars_router
from .tribute import router as tribute_router
from .wata import router as wata_router
from .yookassa import router as yookassa_router
from .yookassa_autopay import router as yookassa_autopay_router
from .yoomoney import router as yoomoney_router


router = Router(name="payments_main_router")
router.callback_query.middleware(BalanceTopupMiddleware())
router.message.middleware(BalanceTopupMiddleware())

PROVIDERS = get_providers(PROVIDERS_ENABLED)

router.include_router(yookassa_autopay_router)
router.include_router(kassai_autopay_router)
router.include_router(overpay_autopay_router)
router.include_router(payhot_autopay_router)
router.include_router(autopay_management_router)
router.include_router(kassa2328_router)
router.include_router(yookassa_router)
router.include_router(payhot_router)
router.include_router(payred_router)

if PROVIDERS.get("YOOMONEY", {}).get("enabled"):
    router.include_router(yoomoney_router)
if PROVIDERS.get("ROBOKASSA", {}).get("enabled"):
    router.include_router(robokassa_router)
if PROVIDERS.get("FREEKASSA", {}).get("enabled"):
    router.include_router(freekassa_router)
if PROVIDERS.get("CRYPTOBOT", {}).get("enabled"):
    router.include_router(cryptobot_router)
if PROVIDERS.get("STARS", {}).get("enabled"):
    router.include_router(stars_router)
if PROVIDERS.get("KASSAI_CARDS", {}).get("enabled") or PROVIDERS.get("KASSAI_SBP", {}).get("enabled"):
    router.include_router(kassai_router)
if PROVIDERS.get("HELEKET", {}).get("enabled"):
    router.include_router(heleket_router)
if PROVIDERS.get("WATA_RU", {}).get("enabled") or PROVIDERS.get("WATA_INT", {}).get("enabled"):
    router.include_router(wata_router)
if PROVIDERS.get("PARITYPAY_SBP", {}).get("enabled"):
    router.include_router(paritypay_router)
if PROVIDERS.get("OVERPAY_CARDS", {}).get("enabled") or PROVIDERS.get("OVERPAY_SBP", {}).get("enabled"):
    router.include_router(overpay_router)
if (
    PROVIDERS.get("PLATEGA_SBP", {}).get("enabled")
    or PROVIDERS.get("PLATEGA_CARDS", {}).get("enabled")
    or PROVIDERS.get("PLATEGA_INT", {}).get("enabled")
    or PROVIDERS.get("PLATEGA_CRYPTO", {}).get("enabled")
):
    router.include_router(platega_router)

router.include_router(tribute_router)
router.include_router(gift_router)
router.include_router(pay_router)
router.include_router(fast_payment_flow_router)

from .gifts import runtime as _gifts_runtime
