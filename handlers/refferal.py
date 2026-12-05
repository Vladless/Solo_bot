import os

from aiogram import F, Router
from aiogram.enums import ParseMode
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineQuery,
    InlineQueryResultArticle,
    InputTextMessageContent,
    Message,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy.ext.asyncio import AsyncSession

from bot import bot
from core.bootstrap import BUTTONS_CONFIG, MODES_CONFIG, MONEY_CONFIG
from database import (
    add_user,
    get_referral_by_referred_id,
    get_referral_stats,
)
from database.access.resolution import TelegramId, UserId, resolve_user_optional
from database.models import User
from database.tariffs import get_tariffs
from logger import logger
from services.formatting import (
    format_days,
    get_referral_link,
    referral_gift_priority_rule,
    referral_new_client_rule,
    referral_rate_groups,
    referral_rate_label,
)
from services.invitation_registration import register_invited_user
from services.payments.currency_rates import format_for_user, money_for_user
from services.tariffs.trial import select_trial_tariff
from settings import texts
from settings.buttons import BACK, INVITE, MAIN_MENU, QR, TOP_FIVE
from settings.config import (
    ADMIN_ID,
    INLINE_MODE,
    REFERRAL_BONUS_PERCENTAGES,
    REFERRAL_QR,
    TOP_REFERRAL_BUTTON,
    USERNAME_BOT,
)
from settings.texts import (
    INVITE_ROW_BONUS,
    INVITE_ROW_LEVEL,
    INVITE_TEXT,
    INVITE_TEXT_NON_INLINE,
    NEW_REFERRAL_NOTIFICATION,
    REFERRAL_OFFERS,
    REFERRAL_PAID_OFFERS,
    REFERRAL_SUCCESS_MSG,
    TOP_REFERRALS_EMPTY_TEXT,
    TOP_REFERRALS_ROW,
    TOP_REFERRALS_TEXT,
)
from utils.referral_codes import decode_referral_code

from .utils import edit_or_send_message, render_text, safe_answer_inline_query


router = Router()


@router.callback_query(F.data == "invite")
@router.message(F.text == "/invite")
async def invite_handler(callback_query_or_message: Message | CallbackQuery, session: AsyncSession):
    if isinstance(callback_query_or_message, CallbackQuery):
        chat_id = TelegramId(callback_query_or_message.from_user.id)
        target_message = callback_query_or_message.message
        language_code = callback_query_or_message.from_user.language_code
    else:
        chat_id = TelegramId(callback_query_or_message.from_user.id)
        target_message = callback_query_or_message
        language_code = callback_query_or_message.from_user.language_code

    referral_link = get_referral_link(chat_id)
    referral_stats = await get_referral_stats(session, chat_id)

    bonus_rows = []
    converted = {}
    groups = referral_rate_groups(REFERRAL_BONUS_PERCENTAGES)
    for source, rates in groups:
        if source and rates:
            bonus_rows.append(source)
        for level, rate in sorted(rates.items()):
            bonus_value = referral_rate_label(rate)
            if rate[0] == "fixed" and MONEY_CONFIG.get("CURRENCY_MODE") in {"USD", "RUB+USD"}:
                if rate not in converted:
                    display, currency, _ = await money_for_user(session, chat_id, rate[1], language_code)
                    converted[rate] = f" ({display})" if currency == "USD" else ""
                bonus_value += converted[rate]
            bonus_rows.append(INVITE_ROW_BONUS.format(level=level, value=bonus_value))

    level_rows = [
        INVITE_ROW_LEVEL.format(level=level, value=stats["total"])
        for level, stats in referral_stats["referrals_by_level"].items()
    ]

    total_bonus_text = await format_for_user(session, chat_id, referral_stats["total_referral_bonus"], language_code)
    invite_message = render_text(
        INVITE_TEXT,
        link=referral_link,
        bonus_table="\n".join(bonus_rows),
        level_table="\n".join(level_rows),
        total=referral_stats["total_referrals"],
        bonus=total_bonus_text,
    )
    if MONEY_CONFIG.get("REFERRAL_REWARD_NEW_ONLY") is True:
        invite_message += f"\n\n<i>{referral_new_client_rule()}</i>"
    if len(groups) > 1:
        invite_message += f"\n\n<i>{referral_gift_priority_rule()}</i>"
    fits_caption = len(invite_message.encode("utf-16-le")) // 2 <= 1024

    inline_mode_enabled = bool(MODES_CONFIG.get("INLINE_MODE_ENABLED", INLINE_MODE))

    builder = InlineKeyboardBuilder()
    if inline_mode_enabled:
        builder.button(text=INVITE, switch_inline_query="invite")
    else:
        invite_text = INVITE_TEXT_NON_INLINE.format(referral_link=referral_link)
        builder.button(text=INVITE, switch_inline_query=invite_text)
    if BUTTONS_CONFIG.get("REFERRAL_QR_BUTTON_ENABLE", REFERRAL_QR):
        builder.button(text=QR, callback_data=f"show_referral_qr|{chat_id}")
    if BUTTONS_CONFIG.get("TOP_REFERRAL_BUTTON_ENABLE", TOP_REFERRAL_BUTTON):
        builder.button(text=TOP_FIVE, callback_data="top_referrals")
    builder.button(text=MAIN_MENU, callback_data="profile")
    builder.adjust(1)

    await edit_or_send_message(
        target_message=target_message,
        text=invite_message,
        reply_markup=builder.as_markup(),
        media_path=os.path.join("img", "pic_invite.jpg") if fits_caption else None,
        force_text=not fits_caption,
        disable_web_page_preview=False,
    )


@router.inline_query(F.query.in_(["referral", "ref", "invite"]))
async def inline_referral_handler(inline_query: InlineQuery, session: AsyncSession):
    referral_link = f"https://telegram.me/{USERNAME_BOT}?start=referral_{inline_query.from_user.id}"

    trial_tariffs = await get_tariffs(session, group_code="trial")
    trial_tariff = select_trial_tariff(trial_tariffs)
    if trial_tariff is None:
        await safe_answer_inline_query(inline_query, results=[], cache_time=0)
        return

    trial_days = trial_tariff["duration_days"]
    trial_price = max(0, int(trial_tariff.get("price_rub") or 0))
    trial_time_formatted = format_days(trial_days)

    results: list[InlineQueryResultArticle] = []

    offers = REFERRAL_PAID_OFFERS if trial_price > 0 else REFERRAL_OFFERS
    for index, offer in enumerate(offers):
        message_text = offer["message"].format(trial_time_formatted=trial_time_formatted, price_rub=trial_price)[:4096]
        title = offer["title"].format(trial_time_formatted=trial_time_formatted, price_rub=trial_price)
        description = offer["description"]

        builder = InlineKeyboardBuilder()
        builder.row(InlineKeyboardButton(text=title, url=referral_link))

        results.append(
            InlineQueryResultArticle(
                id=str(index),
                title=title,
                description=description,
                input_message_content=InputTextMessageContent(
                    message_text=message_text,
                    parse_mode=ParseMode.HTML,
                ),
                reply_markup=builder.as_markup(),
            )
        )

    await safe_answer_inline_query(inline_query, results=results, cache_time=60, is_personal=True)


@router.callback_query(F.data.startswith("show_referral_qr|"))
async def show_referral_qr(callback_query: CallbackQuery):
    try:
        from core.executor import run_cpu
        from utils.cpu_tasks import generate_qr_file

        chat_id = callback_query.data.split("|")[1]
        referral_link = get_referral_link(chat_id)
        qr_path = await run_cpu(generate_qr_file, referral_link, f"/tmp/qrcode_referral_{chat_id}.png")

        builder = InlineKeyboardBuilder()
        builder.row(InlineKeyboardButton(text=BACK, callback_data="invite"))
        builder.row(InlineKeyboardButton(text=MAIN_MENU, callback_data="profile"))

        await edit_or_send_message(
            target_message=callback_query.message,
            text="📷 <b>Ваш QR-код для реферальной ссылки.</b>",
            reply_markup=builder.as_markup(),
            media_path=qr_path,
        )
        os.remove(qr_path)

    except Exception as error:
        logger.error(f"Ошибка при генерации QR-кода для реферальной ссылки: {error}", exc_info=True)
        await callback_query.message.answer("❌ Произошла ошибка при создании QR-кода.")


@router.callback_query(F.data == "top_referrals")
async def top_referrals_handler(callback_query: CallbackQuery, session: AsyncSession):
    user_id = TelegramId(callback_query.from_user.id)
    from database.referrals import get_referral_position, get_top_referrals, get_user_referral_count

    user_referral_count = await get_user_referral_count(session, user_id)

    user_position = 0
    if user_referral_count > 0:
        user_position = await get_referral_position(session, user_referral_count)

    top_referrals = await get_top_referrals(session, limit=5)

    is_admin = user_id in ADMIN_ID
    top_rows = []
    for index, row in enumerate(top_referrals, 1):
        referrer_id = str(row["referrer_user_id"])
        display_id = referrer_id if is_admin else f"{referrer_id[:5]}*****"
        top_rows.append(TOP_REFERRALS_ROW.format(index=index, user=display_id, value=row["referral_count"]))

    if user_referral_count > 0:
        text = render_text(
            TOP_REFERRALS_TEXT,
            top_table="\n".join(top_rows),
            place=user_position,
            invited=user_referral_count,
        )
    else:
        text = render_text(TOP_REFERRALS_EMPTY_TEXT, top_table="\n".join(top_rows))

    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text=BACK, callback_data="invite"))
    builder.row(InlineKeyboardButton(text=MAIN_MENU, callback_data="profile"))

    await edit_or_send_message(
        target_message=callback_query.message,
        text=text,
        reply_markup=builder.as_markup(),
        media_path=None,
        disable_web_page_preview=False,
    )


async def handle_referral_link(
    referral_code: str | int,
    message: Message,
    state: FSMContext,
    session: AsyncSession,
    user_data: dict | None = None,
):
    try:
        referrer_ref = (
            referral_code
            if isinstance(referral_code, UserId | TelegramId)
            else decode_referral_code(str(referral_code))
        )
        referrer = await resolve_user_optional(session, referrer_ref) if referrer_ref is not None else None
        if referrer is None:
            await message.answer("❌ Код приглашения недействителен.")
            return
        user = user_data or message.from_user or message.chat
        user_id = TelegramId(user["tg_id"] if isinstance(user, dict) else user.id)
        referred_user = await resolve_user_optional(session, user_id)

        if referred_user is not None and referrer.id == referred_user.id:
            await message.answer("❌ Вы не можете быть реферальной ссылкой самого себя.")
            return

        existing_referral = await get_referral_by_referred_id(session, user_id)
        if existing_referral:
            await message.answer("❌ Вы уже использовали реферальную ссылку.")
            return

        if isinstance(user, dict):
            inserted = await add_user(session=session, **user)
        else:
            inserted = await add_user(
                session=session,
                tg_id=user.id,
                username=getattr(user, "username", None),
                first_name=getattr(user, "first_name", None),
                last_name=getattr(user, "last_name", None),
                language_code=getattr(user, "language_code", None),
                is_bot=getattr(user, "is_bot", False),
            )

        if inserted is None:
            await message.answer("❌ Вы уже зарегистрированы и не можете стать рефералом.")
            return

        invitee = await session.get(User, inserted)
        registration = await register_invited_user(session, referrer, invitee, context="referral")
        if registration == "exists":
            await message.answer("❌ Вы уже использовали ссылку-приглашение.")
            return

        referrer_label = referrer.tg_id if referrer.tg_id is not None else referrer.id
        if registration == "partner":
            notification = getattr(
                texts,
                "PARTNER_INVITATION_JOINED",
                "Пользователь {referred_id} появился в списке приглашённых вашей партнёрской программы.",
            )
            confirmation = getattr(
                texts, "PARTNER_INVITATION_ACCEPTED", "Вы зарегистрировались по приглашению партнёра."
            )
        else:
            notification = NEW_REFERRAL_NOTIFICATION
            confirmation = REFERRAL_SUCCESS_MSG.format(referrer_tg_id=referrer_label)
        try:
            if referrer.tg_id is not None and referrer.tg_id > 0:
                await bot.send_message(
                    int(referrer.tg_id),
                    notification.format(referred_id=user_id),
                )
        except Exception as error:
            logger.error(f"Не удалось отправить уведомление пригласившему (id={referrer.id}): {error}")

        try:
            await message.answer(confirmation)
        except Exception as error:
            logger.warning(f"Не удалось подтвердить регистрацию приглашённому (id={invitee.id}): {error}")

    except Exception as error:
        logger.error(f"Ошибка при обработке реферальной ссылки {referral_code}: {error}")
        await message.answer("❌ Произошла ошибка при обработке реферальной ссылки.")
        raise
