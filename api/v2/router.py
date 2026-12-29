from fastapi import APIRouter, Depends

from api.mcp.management import router as mcp_management_router
from api.shared.yookassa_page import router as yookassa_page_router
from api.v2.routes import (
    analytics,
    auth,
    bonuses,
    coupons,
    domains,
    flow_bookmark,
    flows,
    gifts,
    identities,
    invitations,
    kassai_autopay,
    keys,
    mail,
    management,
    misc,
    moderator_permissions,
    modules,
    news,
    notifications,
    overpay_autopay,
    pack_settings,
    pack_state,
    partners,
    payhot_autopay,
    payment_links,
    referrals,
    remnawave_install,
    root_router,
    servers,
    settings,
    tariffs,
    tickets,
    tracking_sources,
    users,
    web,
    yookassa_autopay,
    yookassa_refunds,
)
from logger import logger


router = APIRouter()
router.include_router(yookassa_page_router)
router.include_router(mcp_management_router)
router.include_router(remnawave_install.router)
router.include_router(mail.router)

router.include_router(root_router)
try:
    from core.rpc import build_pack_entitlements_router

    router.include_router(build_pack_entitlements_router())
except Exception as exc:
    logger.warning("[Site:Packs] Не удалось подключить маршрут прав на наборы ({})", type(exc).__name__)
router.include_router(auth.router, prefix="/api")
router.include_router(users.router, prefix="/api/users", tags=["Users"])
router.include_router(users.crud_router, prefix="/api/users", tags=["Users"])
router.include_router(keys.user_router, prefix="/api/keys", tags=["Keys"])
router.include_router(keys.stats_router, prefix="/api/admin/keys", tags=["AdminKeys"])
router.include_router(keys.subs_router, prefix="/api/admin/subscriptions", tags=["AdminSubscriptions"])
router.include_router(keys.router, prefix="/api/admin/keys", tags=["AdminKeys"])
router.include_router(bonuses.router, prefix="/api/bonus", tags=["Bonus"])
router.include_router(coupons.admin_list_router, prefix="/api/coupons", tags=["Coupons"])
router.include_router(coupons.router, prefix="/api/coupons", tags=["Coupons"])
router.include_router(
    tickets.router, prefix="/api", tags=["Tickets"], dependencies=[Depends(tickets.require_tickets_enabled)]
)
router.include_router(
    tickets.admin_router,
    prefix="/api/admin",
    tags=["AdminTickets"],
    dependencies=[Depends(tickets.require_tickets_enabled)],
)
router.include_router(servers.stats_router, prefix="/api/servers", tags=["Servers"])
router.include_router(servers.router, prefix="/api/servers", tags=["Servers"])
router.include_router(tariffs.public_router, prefix="/api/tariffs", tags=["Tariffs"])
router.include_router(tariffs.user_tariff_router, prefix="/api/tariffs", tags=["Tariffs"])
router.include_router(tariffs.stats_router, prefix="/api/tariffs", tags=["Tariffs"])
router.include_router(tariffs.router, prefix="/api/tariffs", tags=["Tariffs"])
router.include_router(gifts.stats_router, prefix="/api/gifts", tags=["Gifts"])
router.include_router(gifts.router, prefix="/api/gifts", tags=["Gifts"])
router.include_router(gifts.gift_router, prefix="/api/gifts", tags=["Gifts"])
router.include_router(referrals.router, prefix="/api/referrals", tags=["Referrals"])
router.include_router(partners.stats_router, prefix="/api/partners", tags=["Partners"])
router.include_router(partners.router, prefix="/api/partners", tags=["Partners"])
router.include_router(analytics.router, prefix="/api/analytics", tags=["Analytics"])
router.include_router(payment_links.router, prefix="/api/payment-links", tags=["PaymentLinks"])
router.include_router(yookassa_autopay.router, prefix="/api")
router.include_router(kassai_autopay.router, prefix="/api")
router.include_router(overpay_autopay.router, prefix="/api")
router.include_router(payhot_autopay.router, prefix="/api")
router.include_router(yookassa_refunds.router, prefix="/api")
router.include_router(identities.router, prefix="/api/identities", tags=["Identities"])
router.include_router(misc.router, prefix="/api")
router.include_router(tracking_sources.router, prefix="/api/tracking-sources", tags=["TrackingSources"])
router.include_router(invitations.client_router, prefix="/api/invitation-contests", tags=["InvitationContests"])
router.include_router(invitations.router, prefix="/api/invitations", tags=["Invitations"])
router.include_router(modules.router, prefix="/api")
router.include_router(management.router, prefix="/api/management", tags=["Management"])
router.include_router(moderator_permissions.router, prefix="/api/management", tags=["Management"])
router.include_router(settings.router, prefix="/api/settings", tags=["Settings"])
router.include_router(domains.router)
router.include_router(web.router, prefix="", tags=["Web"])
router.include_router(pack_settings.router, tags=["Web"])
router.include_router(pack_state.router, tags=["Web"])
router.include_router(flow_bookmark.router, tags=["Flows"])
router.include_router(flows.router, prefix="/api", tags=["Flows"])
router.include_router(notifications.router, prefix="/api", tags=["Notifications"])
router.include_router(news.router, prefix="/api/news", tags=["News"])
router.include_router(news.admin_router, prefix="/api/admin/news", tags=["AdminNews"])
