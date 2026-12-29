import os
import re

from typing import Any

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, Message, WebAppInfo
from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy.ext.asyncio import AsyncSession

from audit import record_audit_event
from bot import bot
from core.bootstrap import BUTTONS_CONFIG, MODES_CONFIG
from core.client_origin import INVITE_REFERRAL, INVITE_UTM, set_client_campaign, set_client_invite, set_signup_invites
from database import (
    add_user,
    check_user_exists,
    get_user_snapshot,
)
from database.access.resolution import (
    AmbiguousUserRef,
    TelegramId,
    UserId,
    parse_user_ref,
    resolve_admin_user_ref,
    resolve_user_optional,
)
from database.tracking_sources import record_campaign_start
from database.users import set_source_if_empty
from handlers.captcha import generate_captcha
from handlers.coupons import activate_coupon
from handlers.instructions.instructions import send_instructions
from handlers.keys.create.router import confirm_create_new_key
from handlers.keys.view.router import process_callback_or_message_view_keys
from handlers.payments.gifts import handle_gift_link
from handlers.profile import process_callback_view_profile
from handlers.refferal import invite_handler
from hooks.hook_buttons import insert_hook_buttons
from hooks.hooks import run_hooks
from logger import logger
from middlewares.session import release_session_early
from settings.buttons import (
    ABOUT_VPN,
    BACK,
    CHANNEL,
    DONAT_BUTTON,
    MAIN_MENU,
    SUB_CHANELL,
    SUB_CHANELL_DONE,
    SUPPORT,
    TRIAL_SUB,
)
from settings.config import (
    CAPTCHA_ENABLE,
    CHANNEL_EXISTS,
    CHANNEL_ID,
    CHANNEL_URL,
    DONATIONS_ENABLE,
    SHOW_START_MENU_ONCE,
    SUPPORT_CHAT_URL,
    TRIAL_TIME_DISABLE,
)
from settings.texts import (
    ABOUT_VPN_TEXT,
    NOT_SUBSCRIBED_YET_MSG,
    SUBSCRIPTION_CHECK_ERROR_MSG,
    SUBSCRIPTION_CONFIRMED_MSG,
    SUBSCRIPTION_REQUIRED_MSG,
    WELCOME_TEXT,
)
from utils.referral_codes import decode_referral_code, encode_referral_code

from .admin.panel.keyboard import ADMIN_BTN, AdminPanelCallback
from .refferal import handle_referral_link
from .utils import build_support_button, edit_or_send_message, resolve_actor_data, safe_answer_callback


router = Router()
processing_gifts = set()


async def get_or_load_user_snapshot(
    session: AsyncSession,
    cached_snapshot: tuple[int, int] | None,
    tg_id: int,
) -> tuple[int, int] | None:
    """Возвращает данные клиента из кеша или базы."""
    if cached_snapshot is not None:
        return cached_snapshot
    return await get_user_snapshot(session, TelegramId(tg_id) if tg_id is not None else None)


@router.message(Command("start"))
@router.callback_query(F.data == "start")
async def start_entry(
    event: Message | CallbackQuery,
    state: FSMContext,
    session: Any,
    admin: bool,
    captcha: bool = True,
):
    message = event.message if isinstance(event, CallbackQuery) else event
    try:
        await run_hooks("start_entry", message=message, event=event, state=state, session=session, admin=admin)
    except Exception as e:
        logger.error(f"[Hooks:start_entry] Ошибка: {e}", exc_info=True)

    user_snapshot = None

    captcha_enabled = bool(MODES_CONFIG.get("CAPTCHA_ENABLED", CAPTCHA_ENABLE))
    if captcha_enabled and captcha:
        user_snapshot = await get_user_snapshot(session, TelegramId(message.chat.id))
        if user_snapshot is None:
            captcha_data = await generate_captcha(message, state)
            await edit_or_send_message(message, captcha_data["text"], reply_markup=captcha_data["markup"])
            return

    text = getattr(event, "data", None) or message.text

    user_data = resolve_actor_data(message, actor=event.from_user)

    await process_start_logic(message, state, session, admin, text, user_data, user_snapshot=user_snapshot)


@router.callback_query(F.data == "check_subscription", flags={"popup": True})
async def check_subscription_callback(callback: CallbackQuery, state: FSMContext, session: Any, admin: bool):
    user_id = callback.from_user.id
    try:
        member = await bot.get_chat_member(CHANNEL_ID, user_id)
        if member.status not in ["member", "administrator", "creator"]:
            await prompt_subscription(callback)
            return
        from core.redis_cache import cache_key, cache_set
        from settings.cache_config import SUBSCRIPTION_CACHE_SUBSCRIBED_TTL_SEC

        await cache_set(cache_key("channel_sub", user_id), True, SUBSCRIPTION_CACHE_SUBSCRIBED_TTL_SEC)
        await safe_answer_callback(callback, SUBSCRIPTION_CONFIRMED_MSG)
        data = await state.get_data()
        original_text = data.get("original_text") or callback.message.text
        user_data = resolve_actor_data(callback.message, actor=callback.from_user, saved=data.get("user_data"))
        await state.update_data(user_data=user_data)
        await process_start_logic(callback.message, state, session, admin, original_text, user_data)
    except Exception as e:
        logger.error(f"[CALLBACK] Ошибка подписки: {e}", exc_info=True)
        await safe_answer_callback(callback, SUBSCRIPTION_CHECK_ERROR_MSG, show_alert=True)


async def process_start_logic(
    message: Message,
    state: FSMContext,
    session: Any,
    admin: bool,
    text_to_process: str | None = None,
    user_data: dict | None = None,
    user_snapshot: tuple[int, int] | None = None,
):
    user_data = resolve_actor_data(message, saved=user_data)
    text = text_to_process or message.text or message.caption

    if text and text.startswith("/start "):
        text = text.split(maxsplit=1)[1]

    await state.update_data(original_text=text, user_data=user_data)

    if admin and text:
        user_ref = parse_admin_user_ref(text.strip().lower())
        if user_ref is not None:
            from handlers.admin.users.users_manage import process_user_search

            try:
                user_ref = await resolve_admin_user_ref(session, user_ref)
            except AmbiguousUserRef:
                await message.answer("Ссылка неоднозначна. Найдите клиента через поиск в админке.")
                return
            if user_ref is None:
                await message.answer("Клиент не найден.")
                return
            await state.clear()
            await process_user_search(
                message,
                state,
                session,
                user_ref,
                actor_tg_id=(message.from_user.id if message.from_user else None),
            )
            return

    max_start_payload_len = 256
    max_start_parts = 20
    if text and len(text) > max_start_payload_len:
        text = text[:max_start_payload_len]
    parts = _split_start_payload(text)
    if len(parts) > max_start_parts:
        parts = parts[:max_start_parts]

    campaign = next((part.strip() for part in parts if part.strip().startswith("utm_")), None)
    set_client_invite(None, None)
    set_client_campaign(None)
    set_signup_invites(
        (kind, part.strip()[len(kind) :].lstrip("_"))
        for part in parts
        for kind in ("gift", "referral", "partner")
        if part.strip().startswith(kind)
    )
    if campaign:
        if await record_campaign_start(session, campaign):
            user_data = {**user_data, "source_code": campaign}
            set_client_invite(INVITE_UTM, campaign)
            set_client_campaign(campaign)
        else:
            await message.answer("❌ UTM ссылка не найдена.")
            campaign = None

    gift_detected = False
    coupon_links = []
    if parts:
        for part in parts:
            part = part.strip()
            if not part:
                continue
            await run_hooks("start_link", message=message, state=state, session=session, user_data=user_data, part=part)
            if part.startswith("utm_"):
                continue
            if part.startswith("coupons"):
                coupon_links.append(part)
                continue
            if "gift" in part:
                await state.clear()
                gift_detected = await handle_gift(part, message, state, session, user_data)
                break
            if "referral" in part:
                if not await handle_referral_link_safe(part, message, state, session, user_data):
                    return
                continue

    text = "-".join(parts) if parts else (text or "")

    if not gift_detected:
        await state.clear()
    inserted = None
    if not gift_detected and not await check_user_exists(session, user_data["tg_id"]):
        inserted = await add_user(session=session, **user_data)
    for part in coupon_links:
        await handle_coupon_link(part, message, state, session, admin, user_data)
    if campaign and inserted is None:
        user = await resolve_user_optional(session, TelegramId(user_data["tg_id"]))
        if user is not None and user.source_code is None:
            await set_source_if_empty(session, user.id, campaign)
    if campaign:
        await record_audit_event(
            session,
            event_type="utm_link_opened",
            channel="telegram",
            actor_tg_id=user_data["tg_id"],
            path_or_handler="/start",
            metadata={"campaign": campaign},
        )
    if gift_detected:
        return

    from handlers.legal import legal_gate_passed

    if not await legal_gate_passed(message, session, user_data["tg_id"]):
        return

    tl = (text or "").strip().lower()
    if tl == "trial":
        await confirm_create_new_key(message, state, session)
        return
    if tl == "profile":
        await process_callback_view_profile(message, state, admin, session)
        return
    if tl == "buy":
        await confirm_create_new_key(message, state, session)
        return
    if tl == "subs":
        await process_callback_or_message_view_keys(message, session)
        return
    if tl == "invite":
        await invite_handler(message, session)
        return
    if tl == "instructions":
        await send_instructions(message)
        return
    if tl.startswith("tab_"):
        if await handle_cabinet_tab_link(message, tl[4:]):
            return

    if MODES_CONFIG.get("WEBAPP_ONLY_MODE", False):
        if await show_webapp_only_start(message, os.path.join("img", "pic.jpg")):
            await release_session_early(session)
            return

    trial_key = await get_or_load_user_snapshot(session, user_snapshot, user_data["tg_id"])
    trial = 0
    key_count = 0
    if trial_key is not None:
        trial, key_count = trial_key

    show_start_menu_once = bool(MODES_CONFIG.get("SHOW_START_MENU_ONLY_ONCE", SHOW_START_MENU_ONCE))

    if show_start_menu_once:
        if key_count > 0 or trial == 1:
            await process_callback_view_profile(message, state, admin, session)
        else:
            await show_start_menu(message, admin, session, trial=trial, key_count=key_count)
    else:
        await show_start_menu(message, admin, session, trial=trial, key_count=key_count)


_CABINET_TABS = {"profile", "keys", "instructions", "referrals", "partners", "gifts", "notifications"}


async def handle_cabinet_tab_link(message, tab):
    if tab not in _CABINET_TABS:
        return False
    from core.settings.web_config import get_site_url, is_web_enabled, is_web_open_in_browser

    if not is_web_enabled():
        return False
    site_url = get_site_url()
    if not site_url:
        return False
    from settings.buttons import WEB_CABINET

    builder = InlineKeyboardBuilder()
    if is_web_open_in_browser():
        button = InlineKeyboardButton(text=WEB_CABINET, url=f"{site_url}/dashboard?tab={tab}")
    else:
        button = InlineKeyboardButton(
            text=WEB_CABINET,
            web_app=WebAppInfo(url=f"{site_url}/dashboard?tab={tab}&webapp=1"),
        )
    builder.row(button)
    await message.answer(WELCOME_TEXT, reply_markup=builder.as_markup())
    return True


async def handle_coupon_link(part, message, state, session, admin, user_data):
    code = part.partition("coupons")[2].removeprefix("_")
    await activate_coupon(message, state, session, code, admin=admin, user_data=user_data)


async def handle_gift(part, message, state, session, user_data):
    gift_id = part.split("gift")[1].strip("_")
    if not gift_id:
        await message.answer("❌ Неверный формат ссылки на подарок.")
        await process_callback_view_profile(message, state, False, session)
        return False
    if gift_id in processing_gifts:
        await message.answer("⏳ Подарок уже обрабатывается, подождите...")
        await process_callback_view_profile(message, state, False, session)
        return False
    processing_gifts.add(gift_id)
    try:
        gift_results = await run_hooks(
            "gift_activation", gift_id=gift_id, message=message, state=state, session=session, user_data=user_data
        )
        if gift_results and "SUCCESS" in gift_results:
            return True
        await handle_gift_link(gift_id, message, state, session, user_data=user_data)
        return True
    finally:
        processing_gifts.discard(gift_id)


_START_DIRECTIVE_RE = re.compile(r"^(?:coupons|gift|referral|utm|partner)[_a-z]*", re.IGNORECASE)


def parse_admin_user_ref(payload: str) -> int | None:
    """Извлекает ссылку на клиента из команды запуска."""
    if not payload.startswith("suser_"):
        return None
    try:
        return parse_user_ref(payload[6:])
    except ValueError:
        return None


def _split_start_payload(text: str | None) -> list[str]:
    """Разделяет команды запуска, сохраняя коды партнёров и рефералов."""
    if not text:
        return []
    chunks = text.split("-")
    parts: list[str] = []
    for chunk in chunks:
        if parts and not _START_DIRECTIVE_RE.match(chunk):
            parts[-1] = f"{parts[-1]}-{chunk}"
            continue
        parts.append(chunk)
    return parts


async def handle_referral_link_safe(part, message, state, session, user_data) -> bool:
    try:
        referrer_ref = decode_referral_code(part.removeprefix("referral").lstrip("_"))
        referrer = await resolve_user_optional(session, referrer_ref) if referrer_ref is not None else None
        if referrer is None:
            await message.answer("❌ Код приглашения недействителен.")
            return True
        invite_ref = encode_referral_code(referrer.id) if isinstance(referrer_ref, UserId) else referrer.tg_id
        set_client_invite(INVITE_REFERRAL, invite_ref)
        if referrer.tg_id is not None:
            results = await run_hooks(
                "referral_link",
                referrer_id=int(referrer.tg_id),
                message=message,
                state=state,
                session=session,
                user_data=user_data,
            )
            if results and "HANDLED" in results:
                return True
        await handle_referral_link(referrer_ref, message, state, session, user_data)
        return True
    except Exception as e:
        logger.warning("[Referral] Ошибка обработки реферальной ссылки '{}': {}", part, e)
        await session.rollback()
        return False


async def prompt_subscription(callback: CallbackQuery):
    await safe_answer_callback(callback, NOT_SUBSCRIBED_YET_MSG, show_alert=True)
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text=SUB_CHANELL, url=CHANNEL_URL))
    kb.row(InlineKeyboardButton(text=SUB_CHANELL_DONE, callback_data="check_subscription"))
    await edit_or_send_message(callback.message, SUBSCRIPTION_REQUIRED_MSG, reply_markup=kb.as_markup())


async def show_webapp_only_start(message: Message, image_path: str) -> bool:
    """Показывает стартовый экран со ссылкой на приложение."""
    from handlers.notifications.webapp_only import webapp_only_markup

    markup = webapp_only_markup()
    if markup is None:
        return False
    await edit_or_send_message(message, WELCOME_TEXT, reply_markup=markup, media_path=image_path)
    return True


async def show_start_menu(
    message: Message,
    admin: bool,
    session: AsyncSession,
    trial: int | None = None,
    key_count: int | None = None,
):
    image_path = os.path.join("img", "pic.jpg")
    kb = InlineKeyboardBuilder()

    if MODES_CONFIG.get("WEBAPP_ONLY_MODE", False):
        if await show_webapp_only_start(message, image_path):
            await release_session_early(session)
            return

    if trial is None or key_count is None:
        snap = await get_user_snapshot(session, TelegramId(message.chat.id))
        if snap is None:
            trial_status = 0
            key_cnt = 0
        else:
            trial_status, key_cnt = snap
    else:
        trial_status = trial
        key_cnt = key_count or 0

    trial_time_disable = bool(MODES_CONFIG.get("TRIAL_TIME_DISABLED", TRIAL_TIME_DISABLE))

    show_trial = (trial_status in (-1, 0)) and (not trial_time_disable) and (key_cnt == 0)
    show_profile = (key_cnt > 0) or (
        (
            (not bool(MODES_CONFIG.get("SHOW_START_MENU_ONLY_ONCE", SHOW_START_MENU_ONCE)))
            or (trial_status not in (-1, 0))
            or trial_time_disable
        )
        and (not show_trial)
    )

    if show_trial:
        kb.row(InlineKeyboardButton(text=TRIAL_SUB, callback_data="create_key"))
    if show_profile:
        kb.row(InlineKeyboardButton(text=MAIN_MENU, callback_data="profile"))

    channel_enabled = bool(BUTTONS_CONFIG.get("CHANNEL_BUTTON_ENABLE", CHANNEL_EXISTS))
    bottom_row = []
    if SUPPORT_CHAT_URL:
        bottom_row.append(InlineKeyboardButton(text=SUPPORT, url=SUPPORT_CHAT_URL))
    if channel_enabled and CHANNEL_URL:
        bottom_row.append(InlineKeyboardButton(text=CHANNEL, url=CHANNEL_URL))
    if bottom_row:
        kb.row(*bottom_row)

    if admin:
        kb.row(InlineKeyboardButton(text=ADMIN_BTN, callback_data=AdminPanelCallback(action="admin").pack()))

    try:
        module_buttons = await run_hooks(
            "start_menu", chat_id=message.chat.id, session=session, trial=trial_status, key_count=key_cnt
        )
        kb = insert_hook_buttons(kb, module_buttons)
    except Exception as e:
        logger.error(f"[Hooks:start_menu] Ошибка вставки кнопов: {e}", exc_info=True)

    kb.row(InlineKeyboardButton(text=ABOUT_VPN, callback_data="about_vpn"))

    await release_session_early(session)
    await edit_or_send_message(message, WELCOME_TEXT, reply_markup=kb.as_markup(), media_path=image_path)


@router.callback_query(F.data == "about_vpn")
async def handle_about_vpn(callback: CallbackQuery, session: AsyncSession):
    user_id = callback.from_user.id
    snap = await get_user_snapshot(session, TelegramId(user_id))
    trial = 0 if snap is None else snap[0]
    show_start_menu_once = bool(MODES_CONFIG.get("SHOW_START_MENU_ONLY_ONCE", SHOW_START_MENU_ONCE))
    back_target = "profile" if show_start_menu_once and trial > 0 else "start"

    kb = InlineKeyboardBuilder()
    if BUTTONS_CONFIG.get("DONATIONS_BUTTON_ENABLE", DONATIONS_ENABLE):
        kb.row(InlineKeyboardButton(text=DONAT_BUTTON, callback_data="donate"))

    if MODES_CONFIG.get("SUPPORT_TRIAGE_ENABLED", False):
        from handlers.support_triage import TriageCallback

        kb.row(InlineKeyboardButton(text=SUPPORT, callback_data=TriageCallback(action="root").pack()))
    else:
        support_btn = await build_support_button()
        if support_btn:
            kb.row(support_btn)
    if BUTTONS_CONFIG.get("CHANNEL_BUTTON_ENABLE", CHANNEL_EXISTS):
        kb.row(InlineKeyboardButton(text=CHANNEL, url=CHANNEL_URL))

    from handlers.legal import legal_doc_buttons

    for legal_button in legal_doc_buttons():
        kb.row(legal_button)

    module_buttons = await run_hooks("about_menu", chat_id=user_id, trial=trial, session=session)
    kb = insert_hook_buttons(kb, module_buttons)

    kb.row(InlineKeyboardButton(text=BACK, callback_data=back_target))

    text = ABOUT_VPN_TEXT
    text_hooks = await run_hooks("about_text", chat_id=user_id, trial=trial, session=session)
    if text_hooks:
        text = text_hooks[0]

    await edit_or_send_message(
        callback.message,
        text,
        reply_markup=kb.as_markup(),
        media_path=os.path.join("img", "pic.jpg"),
        force_text=False,
    )
