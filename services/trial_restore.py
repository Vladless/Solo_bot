from datetime import UTC, datetime

from sqlalchemy import exists, select, update

from core.settings.modes_config import MODES_CONFIG
from core.settings.notifications_config import NOTIFICATIONS_CONFIG
from database.broadcast_delivery import save_audience
from database.broadcasts import restored_trial_recipients
from database.models import Key, User
from database.scheduled_broadcasts import create_scheduled_broadcast
from database.tariffs import get_tariffs
from database.users import invalidate_trial_profiles
from logger import logger
from services.formatting import format_days
from services.tariffs.trial import select_trial_tariff
from settings import buttons, texts


def trial_notifications_enabled() -> bool:
    """Проверяет доступность уведомлений о возврате пробного периода."""
    return NOTIFICATIONS_CONFIG.get("TRIAL_RESTORED_ENABLED") is True and not MODES_CONFIG.get("TRIAL_TIME_DISABLED")


async def trial_restored_text(session) -> str | None:
    """Формирует сообщение по актуальным условиям пробного тарифа."""
    if not trial_notifications_enabled():
        return None
    tariff = select_trial_tariff(await get_tariffs(session, group_code="trial"))
    if not tariff or int(tariff.get("duration_days") or 0) <= 0:
        return None
    price = max(0, int(tariff.get("price_rub") or 0))
    template = texts.TRIAL_RESTORED_PAID_MSG if price else texts.TRIAL_RESTORED_MSG
    return template.format(trial_time_formatted=format_days(int(tariff["duration_days"])), price_rub=price)


async def queue_trial_restored(session, user_ids: list[int]) -> None:
    """Сохраняет уведомления в транзакции восстановления с фиксированным списком клиентов."""
    if not user_ids or not trial_notifications_enabled():
        return
    try:
        async with session.begin_nested():
            text = await trial_restored_text(session)
            if not text:
                return
            recipients = await restored_trial_recipients(session, user_ids)
            if not recipients:
                return
            job = await create_scheduled_broadcast(
                session,
                created_by_tg_id=None,
                send_to="trial_restored",
                channel="bot",
                cluster_name=None,
                text=text,
                photo=None,
                keyboard_json={"inline_keyboard": [[{"text": buttons.TRIAL_BONUS, "callback_data": "create_key"}]]},
                scheduled_for=datetime.now(UTC),
                workers=5,
                messages_per_second=20,
            )
            await save_audience(session, job, recipients)
    except Exception:
        logger.exception("[Trial] Не удалось поставить уведомления о восстановлении в очередь")


async def restore_trials_without_keys(session, targets: list[int] | None = None) -> int:
    """Возвращает использованный пробный период только клиентам без подписок."""
    stmt = (
        update(User)
        .where(User.trial == 1, ~exists(select(Key.user_id).where(Key.user_id == User.id)))
        .values(trial=0)
        .returning(User.id, User.tg_id)
    )
    rows = []
    if targets is None:
        rows = (await session.execute(stmt)).all()
    else:
        for start in range(0, len(targets), 500):
            batch = targets[start : start + 500]
            rows.extend((await session.execute(stmt.where(User.id.in_(batch)))).all())
    if rows:
        await invalidate_trial_profiles(session, rows)
        await queue_trial_restored(session, [uid for uid, _ in rows])
    return len(rows)
