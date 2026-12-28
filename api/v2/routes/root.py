import asyncio
import os
import re
import time

import aiohttp

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy.ext.asyncio import AsyncSession

from api.depends import get_session
from api.shared.operation_catalog import operation_versions
from api.shared.partners import partner_feature_enabled as _partner_feature_enabled
from core.bootstrap import BUTTONS_CONFIG, MODES_CONFIG, MONEY_CONFIG, PAYMENTS_CONFIG
from core.defaults import DEFAULT_WEB_CONFIG
from core.executor import run_io
from core.settings.bonus_config import is_daily_bonus_enabled
from core.settings.buttons_config import referral_button_enabled
from core.settings.money_config import CASHBACK_RATE_FIELDS, cashback_rate, get_currency_mode
from core.settings.payhot_autopay_config import available_payment_methods, is_payhot_autopay_enabled
from core.settings.web_config import (
    WEB_CONFIG,
    get_email_binding_reminder_interval_days,
    get_site_mode,
    is_email_binding_reminder_enabled,
    is_webapp_only,
    telegram_web_app_return_base,
)
from logger import logger
from mail import smtp_configured
from services.payments.providers import (
    TELEGRAM_ONLY_PROVIDER_IDS,
    get_providers_with_hooks,
    get_web_link_provider_ids,
)
from services.payments.web_methods import web_methods
from settings import (
    buttons as payment_buttons,
    texts,
)
from settings.config import (
    API_TOKEN,
    BALANCE_BUTTON,
    CAPTCHA_ENABLE,
    CHANNEL_EXISTS,
    CHANNEL_REQUIRED,
    CONNECT_ANDROID,
    CONNECT_IOS,
    CONNECT_MACOS,
    CONNECT_WINDOWS,
    DONATIONS_ENABLE,
    DOWNLOAD_ANDROID,
    DOWNLOAD_IOS,
    DOWNLOAD_MACOS,
    DOWNLOAD_PC,
    GIFT_BUTTON,
    HAPP_CRYPTOLINK,
    HWID_RESET_BUTTON,
    INSTRUCTIONS_BUTTON,
    PROJECT_NAME,
    REDIS_URL,
    REFERRAL_QR,
    REMNAWAVE_WEBAPP,
    REMNAWAVE_WEBAPP_OPEN_IN_BROWSER,
    TELEGRAM_WEBAPP_SHORT_NAME,
    TOP_REFERRAL_BUTTON,
    TRIAL_TIME_DISABLE,
    USERNAME_BOT,
    USE_COUNTRY_SELECTION,
)


router = APIRouter(tags=["Root"])


@router.get("/api", include_in_schema=False)
async def root():
    return {"message": "SoloBot API v2", "docs": "/api/docs"}


@router.get("/api/version", include_in_schema=True)
async def version():
    bot_version = ""
    try:
        from utils.versioning import get_version

        bot_version = get_version(include_git_info=False)
    except Exception:
        bot_version = ""
    return {"version": 2, "api": "v2", "bot_version": bot_version}


@router.get("/api/telegram-widget-bot", include_in_schema=True)
async def telegram_widget_bot():
    """Публичные параметры Telegram и имя проекта для веб-клиента."""
    bot_username = str(USERNAME_BOT or "").replace("@", "").strip()
    project_name = (PROJECT_NAME or "Solo").strip() if isinstance(PROJECT_NAME, str) else "Solo"
    bot_id, separator, bot_secret = str(API_TOKEN or "").partition(":")
    telegram_bot_id = bot_id if separator and bot_secret.strip() and re.fullmatch(r"[1-9][0-9]*", bot_id) else ""
    telegram_client_id = ""
    try:
        from settings.config import TELEGRAM_CLIENT_ID

        telegram_client_id = str(TELEGRAM_CLIENT_ID).strip()
    except ImportError:
        pass
    return {
        "bot_username": bot_username,
        "project_name": project_name,
        "telegram_client_id": telegram_client_id,
        "telegram_bot_id": telegram_bot_id,
    }


@router.get("/api/site/init-state", include_in_schema=True)
async def site_init_state(session: AsyncSession = Depends(get_session)):
    """Возвращает готовность сайта и источники фреймов опубликованного дизайна."""
    from database.site_state import is_site_initialized
    from database.web_layout import active_pack_frame_sources, active_widget_sources

    initialized = await is_site_initialized(session)
    frame_sources = await active_pack_frame_sources(session) if initialized else []
    state = {"initialized": bool(initialized), "frame_sources": frame_sources}
    if initialized:
        try:
            sources = await active_widget_sources(session, frame_sources)
        except Exception as exc:
            logger.warning("[Site] Не удалось получить источники виджетов ({})", type(exc).__name__)
        else:
            if sources:
                state["widget_sources"] = sources
    return state


@router.get("/api/site/revision", include_in_schema=True)
async def site_revision(session: AsyncSession = Depends(get_session)):
    """Возвращает текущую ревизию контента для обновления кэша сайта."""
    from database.site_revision import get_site_revision

    revision = await get_site_revision(session)
    return {"revision": int(revision)}


@router.get("/api/payment-methods")
async def payment_methods(response: Response) -> dict:
    """Возвращает актуальные публичные формы подключённых веб-касс."""
    response.headers["Cache-Control"] = "no-store"
    return {"methods": await web_methods()}


@router.get("/api/site-config", include_in_schema=True)
async def site_config(session: AsyncSession = Depends(get_session)):
    """Настройки витрины и кабинета для веб-клиента (флаги из runtime-конфигов бота)."""
    bot_username = USERNAME_BOT.replace("@", "").strip()
    providers_map = await get_providers_with_hooks(dict(PAYMENTS_CONFIG or {}))
    pay_flags = {name: bool(cfg.get("enabled")) for name, cfg in providers_map.items()}
    pay_flags["PAYHOT_AUTOPAY"] = is_payhot_autopay_enabled()
    any_pay = any(pay_flags.values())
    web_link_set = set(get_web_link_provider_ids())
    tg_only_set = set(TELEGRAM_ONLY_PROVIDER_IDS)
    web_link_provider_ids = [name for name in providers_map if name in web_link_set and pay_flags.get(name)]
    telegram_only_provider_ids = [name for name in providers_map if name in tg_only_set and pay_flags.get(name)]
    currency_mode, currency_one_screen = get_currency_mode()
    cashback_rates = {operation: cashback_rate(operation) for operation in CASHBACK_RATE_FIELDS}

    webapp_short = str(TELEGRAM_WEBAPP_SHORT_NAME or "").strip() or None
    webapp_return_base = telegram_web_app_return_base()

    from api.v2.routes.partners import partners_table_exists
    from services.web.notify_rules import load_rules as load_notify_rules

    partner_enabled = await run_io(_partner_feature_enabled) and await partners_table_exists(session)

    from sqlalchemy import select

    from core.redis_cache import cache_get, cache_key, cache_set
    from database.models import WebFlow
    from database.site_revision import get_site_revision

    rev = await get_site_revision(session)
    trial_key = cache_key("trial_flow_ids", session.info.get("site_schema", "primary"), rev)
    trial_flow_ids = await cache_get(trial_key)
    if not isinstance(trial_flow_ids, list):
        trial_flow_ids = []
        flows_rows = await session.execute(select(WebFlow.id, WebFlow.nodes))
        for flow_id, nodes in flows_rows.all():
            for node in nodes or []:
                if not isinstance(node, dict):
                    continue
                action_cfg = node.get("action_config")
                if isinstance(action_cfg, dict) and action_cfg.get("action_type") == "activate-trial":
                    trial_flow_ids.append(flow_id)
                    break
        await cache_set(trial_key, trial_flow_ids, 300)

    from api.v2.schemas.marketing import SETTING_KEY, public_marketing
    from database.settings import get_setting

    marketing = public_marketing(await get_setting(session, SETTING_KEY))
    showcase_mode = bool(await get_setting(session, "web_showcase_mode", False))

    from api.v2.routes.auth.google import google_configured
    from api.v2.routes.auth.yandex import yandex_configured

    return {
        **({"marketing": marketing} if marketing else {}),
        "bot_username": bot_username or None,
        "showcase_mode": showcase_mode,
        "operation_versions": operation_versions(),
        "telegram_web_app_short_name": webapp_short,
        "telegram_web_app_return_base": webapp_return_base,
        "project_name": (PROJECT_NAME or "Solo").strip() if isinstance(PROJECT_NAME, str) else "Solo",
        "site_mode": get_site_mode(),
        "maintenance": bool(WEB_CONFIG.get("WEB_MAINTENANCE_MODE", False)),
        "auth": {
            "telegram_login_enabled": bool(bot_username),
            "email_code_login_enabled": (
                False if is_webapp_only() else bool(MODES_CONFIG.get("WEB_EMAIL_CODE_LOGIN_ENABLED", True))
            ),
            "google_login_enabled": False if is_webapp_only() else google_configured(),
            "yandex_login_enabled": False if is_webapp_only() else yandex_configured(),
            "email_binding_reminder": {
                "enabled": (
                    is_email_binding_reminder_enabled() and smtp_configured() and bool(str(REDIS_URL or "").strip())
                ),
                "interval_days": get_email_binding_reminder_interval_days(),
            },
        },
        "webapp_only": {
            "title": str(WEB_CONFIG.get("WEBAPP_ONLY_TITLE") or DEFAULT_WEB_CONFIG["WEBAPP_ONLY_TITLE"]),
            "text": str(WEB_CONFIG.get("WEBAPP_ONLY_TEXT") or DEFAULT_WEB_CONFIG["WEBAPP_ONLY_TEXT"]),
            "button": str(WEB_CONFIG.get("WEBAPP_ONLY_BUTTON") or DEFAULT_WEB_CONFIG["WEBAPP_ONLY_BUTTON"]),
        },
        "mobile": {
            "prefer_mini_app_on_telegram_mobile": bool(MODES_CONFIG.get("PREFER_MINI_APP_ON_TELEGRAM_MOBILE", False)),
        },
        "features": {
            "channel_enabled": bool(BUTTONS_CONFIG.get("CHANNEL_BUTTON_ENABLE", CHANNEL_EXISTS)),
            "donations_enabled": bool(BUTTONS_CONFIG.get("DONATIONS_BUTTON_ENABLE", DONATIONS_ENABLE)),
            "balance_enabled": bool(BUTTONS_CONFIG.get("BALANCE_BUTTON_ENABLE", BALANCE_BUTTON)),
            "referral_qr_enabled": bool(BUTTONS_CONFIG.get("REFERRAL_QR_BUTTON_ENABLE", REFERRAL_QR)),
            "instructions_enabled": bool(BUTTONS_CONFIG.get("INSTRUCTIONS_BUTTON_ENABLE", INSTRUCTIONS_BUTTON)),
            "gift_enabled": bool(BUTTONS_CONFIG.get("GIFT_BUTTON_ENABLE", GIFT_BUTTON)),
            "referral_enabled": referral_button_enabled(),
            "top_referral_enabled": bool(BUTTONS_CONFIG.get("TOP_REFERRAL_BUTTON_ENABLE", TOP_REFERRAL_BUTTON)),
            "coupon_enabled": bool(BUTTONS_CONFIG.get("COUPON_BUTTON_ENABLE", True)),
            "qr_subscription_enabled": bool(MODES_CONFIG.get("HAPP_CRYPTOLINK_ENABLED", HAPP_CRYPTOLINK)),
            "hwid_reset_enabled": bool(BUTTONS_CONFIG.get("HWID_RESET_BUTTON_ENABLE", HWID_RESET_BUTTON)),
            "country_selection_enabled": bool(MODES_CONFIG.get("COUNTRY_SELECTION_ENABLED", USE_COUNTRY_SELECTION)),
            "captcha_enabled": bool(MODES_CONFIG.get("CAPTCHA_ENABLED", CAPTCHA_ENABLE)),
            "channel_check_enabled": bool(MODES_CONFIG.get("CHANNEL_CHECK_ENABLED", CHANNEL_REQUIRED)),
            "trial_enabled": not bool(MODES_CONFIG.get("TRIAL_TIME_DISABLED", TRIAL_TIME_DISABLE))
            and not bool(MODES_CONFIG.get("WEB_TRIAL_DISABLED", False)),
            "trial_flow_ids": trial_flow_ids,
            "mini_app_enabled": bool(MODES_CONFIG.get("REMNAWAVE_WEBAPP_ENABLED", REMNAWAVE_WEBAPP)),
            "mini_app_open_in_browser": bool(
                MODES_CONFIG.get("REMNAWAVE_WEBAPP_OPEN_IN_BROWSER", REMNAWAVE_WEBAPP_OPEN_IN_BROWSER)
            ),
            "partner_enabled": partner_enabled,
            "support_tickets_enabled": bool(MODES_CONFIG.get("SUPPORT_TICKETS_ENABLED", False)),
            "daily_bonus_enabled": is_daily_bonus_enabled(),
            "custom_notifications_enabled": any(rule["enabled"] for rule in await load_notify_rules(session)),
        },
        "payments": {
            "any_enabled": any_pay,
            "any_web_link_enabled": bool(web_link_provider_ids),
            "any_telegram_only_enabled": bool(telegram_only_provider_ids),
            "web_link_provider_ids": web_link_provider_ids,
            "provider_labels": {name: getattr(payment_buttons, name, name) for name in web_link_provider_ids},
            "web_methods": await web_methods(providers_map),
            "payhot_phone_label": texts.PAYHOT_WEB_PHONE_LABEL,
            "payhot_phone_placeholder": texts.PAYHOT_WEB_PHONE_PLACEHOLDER,
            "payhot_phone_invalid": texts.PAYHOT_WEB_PHONE_INVALID,
            "payhot_autopay_methods": available_payment_methods(),
            "telegram_only_provider_ids": telegram_only_provider_ids,
            "yookassa_enabled": pay_flags.get("YOOKASSA", False),
            "yoomoney_enabled": pay_flags.get("YOOMONEY", False),
            "robokassa_enabled": pay_flags.get("ROBOKASSA", False),
            "kassai_cards_enabled": pay_flags.get("KASSAI_CARDS", False),
            "kassai_sbp_enabled": pay_flags.get("KASSAI_SBP", False),
            "kassai_sberpay_enabled": pay_flags.get("KASSAI_SBERPAY", False),
            "tribute_enabled": pay_flags.get("TRIBUTE", False),
            "heleket_enabled": pay_flags.get("HELEKET", False),
            "cryptobot_enabled": pay_flags.get("CRYPTOBOT", False),
            "freekassa_enabled": pay_flags.get("FREEKASSA", False),
            "stars_enabled": pay_flags.get("STARS", False),
        },
        "money": {
            "currency_mode": currency_mode,
            "currency_one_screen": currency_one_screen,
            "cashback_enabled": any(cashback_rates.values()),
            "cashback_percent": cashback_rates["balance_topup"],
            "cashback_mode": MONEY_CONFIG.get("CASHBACK_MODE", "payments"),
            "cashback_rates": cashback_rates,
        },
        "connect": {
            "ios": str(CONNECT_IOS or "").strip() or None,
            "android": str(CONNECT_ANDROID or "").strip() or None,
            "macos": str(CONNECT_MACOS or "").strip() or None,
            "windows": str(CONNECT_WINDOWS or "").strip() or None,
            "download_ios": str(DOWNLOAD_IOS or "").strip() or None,
            "download_android": str(DOWNLOAD_ANDROID or "").strip() or None,
            "download_macos": str(DOWNLOAD_MACOS or "").strip() or None,
            "download_windows": str(DOWNLOAD_PC or "").strip() or None,
        },
    }


_UPDATE_CHECK_CACHE: dict[str, object] = {"fetched_at": 0.0, "data": None}
_UPDATE_CHECK_LOCK = asyncio.Lock()
_UPDATE_CHECK_TTL_SEC = 600
_SEMVER_RE = re.compile(
    r"^v?(?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)(?:-(?P<pre>[0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$"
)


def _parse_semver(tag: str) -> tuple[int, int, int, int, tuple[tuple[int, int | str], ...]] | None:
    """Разбирает тег версии в кортеж для сравнения по правилам SemVer."""
    match = _SEMVER_RE.match(tag.strip())
    if not match:
        return None
    major = int(match.group("major"))
    minor = int(match.group("minor"))
    patch = int(match.group("patch"))
    pre_raw = match.group("pre")
    if not pre_raw:
        return (major, minor, patch, 1, ())
    identifiers: list[tuple[int, int | str]] = []
    for part in pre_raw.split("."):
        if part.isdigit():
            identifiers.append((0, int(part)))
        else:
            identifiers.append((1, part))
    return (major, minor, patch, 0, tuple(identifiers))


async def _fetch_ghcr_tags(image: str) -> list[str]:
    """Собирает теги образа из всех страниц GHCR."""
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
        token_url = f"https://ghcr.io/token?scope=repository:{image}:pull"
        async with session.get(token_url) as token_resp:
            if token_resp.status != 200:
                return []
            token_data = await token_resp.json()
            token = str(token_data.get("token") or "").strip()
            if not token:
                return []
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        all_tags: list[str] = []
        next_url: str | None = f"https://ghcr.io/v2/{image}/tags/list?n=1000"
        guard = 0
        while next_url and guard < 20:
            guard += 1
            async with session.get(next_url, headers=headers) as tags_resp:
                if tags_resp.status != 200:
                    break
                payload = await tags_resp.json()
                page_tags = payload.get("tags") or []
                if isinstance(page_tags, list):
                    all_tags.extend(str(t) for t in page_tags)
                link_header = tags_resp.headers.get("Link") or ""
            next_url = None
            for part in link_header.split(","):
                part = part.strip()
                if not part or 'rel="next"' not in part:
                    continue
                inner = part.split(";", 1)[0].strip()
                if inner.startswith("<") and inner.endswith(">"):
                    inner = inner[1:-1]
                if inner.startswith("/"):
                    next_url = f"https://ghcr.io{inner}"
                else:
                    next_url = inner
                break
        return all_tags


def _is_dev_version(v: str) -> bool:
    return "-dev" in v or "dev." in v


def _latest_for_channel(tags: list[str], dev: bool) -> str | None:
    versions = []
    for raw in tags:
        parsed = _parse_semver(str(raw))
        if parsed is None:
            continue
        is_dev = _is_dev_version(str(raw))
        if is_dev == dev:
            versions.append((parsed, str(raw)))
    if not versions:
        return None
    versions.sort(key=lambda item: item[0], reverse=True)
    return versions[0][1]


@router.get("/api/meta/update-check", include_in_schema=True)
async def update_check(current: str | None = Query(default=None)):
    """Проверяет обновления образа в канале текущей версии."""
    current_v = (current or "").strip()
    image = (os.environ.get("GHCR_IMAGE") or "vladless/solo-brick").strip()
    if not image:
        return {"current": current_v or None, "latest": None, "hasUpdate": False}

    now = time.time()
    is_dev = _is_dev_version(current_v) if current_v else True
    cache_key = f"data-{'dev' if is_dev else 'release'}"

    cached = _UPDATE_CHECK_CACHE.get(cache_key)
    fetched_at = float(_UPDATE_CHECK_CACHE.get("fetched_at") or 0.0)
    if cached is not None and now - fetched_at < _UPDATE_CHECK_TTL_SEC:
        cached_resp = dict(cached)
        cached_resp["current"] = current_v or None
        if current_v:
            cur = _parse_semver(current_v)
            nxt = _parse_semver(str(cached_resp.get("latest") or ""))
            cached_resp["hasUpdate"] = bool(cur and nxt and nxt > cur)
        return cached_resp

    latest: str | None = None
    async with _UPDATE_CHECK_LOCK:
        fetched_at = float(_UPDATE_CHECK_CACHE.get("fetched_at") or 0.0)
        if now - fetched_at < _UPDATE_CHECK_TTL_SEC:
            cached = _UPDATE_CHECK_CACHE.get(cache_key)
            if cached is not None:
                cached_resp = dict(cached)
                cached_resp["current"] = current_v or None
                if current_v:
                    cur = _parse_semver(current_v)
                    nxt = _parse_semver(str(cached_resp.get("latest") or ""))
                    cached_resp["hasUpdate"] = bool(cur and nxt and nxt > cur)
                return cached_resp
        try:
            tags = await _fetch_ghcr_tags(image)
            latest_dev = _latest_for_channel(tags, dev=True)
            latest_rel = _latest_for_channel(tags, dev=False)
            _UPDATE_CHECK_CACHE["data-dev"] = {"latest": latest_dev, "hasUpdate": False, "image": image}
            _UPDATE_CHECK_CACHE["data-release"] = {"latest": latest_rel, "hasUpdate": False, "image": image}
            _UPDATE_CHECK_CACHE["fetched_at"] = now
            latest = latest_dev if is_dev else latest_rel
        except Exception:
            latest = None

    has_update = False
    if current_v and latest:
        cur = _parse_semver(current_v)
        nxt = _parse_semver(latest)
        if cur and nxt:
            has_update = nxt > cur

    return {
        "current": current_v or None,
        "latest": latest,
        "hasUpdate": has_update,
        "image": image or None,
        "channel": "dev" if is_dev else "release",
        "checkedAt": int(now),
    }
