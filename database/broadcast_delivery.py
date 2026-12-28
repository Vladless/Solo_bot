from datetime import UTC, datetime, timedelta
from hashlib import sha256

from sqlalchemy import func, insert, select, update

from database.access.resolution import UserId
from database.broadcasts import get_broadcast_addresses, parse_channels
from database.models.notifications import (
    BroadcastDelivery as Delivery,
    ScheduledBroadcast as Job,
)
from database.scheduled_broadcasts import LEASE_SECONDS


def email_key(address: str) -> str:
    """Сопоставляет почту без сохранения адреса в журнале доставки."""
    return sha256(address.strip().lower().encode()).hexdigest()


def _owned(run):
    """Проверяет право текущего процесса на новую отправку."""
    return (Job.id == run.run_id, Job.status == "running", Job.worker_token == run.worker_token)


async def renew_lease(session, run) -> bool:
    """Продлевает выполнение только для текущего процесса."""
    result = await session.execute(
        update(Job).where(*_owned(run)).values(lease_until=datetime.now(UTC) + timedelta(seconds=LEASE_SECONDS))
    )
    return bool(result.rowcount)


async def saved_audience(session, broadcast_id: str) -> list:
    """Возвращает исходную аудиторию без повторного отбора по тарифам и датам."""
    ids = await session.scalars(select(Delivery.user_id).where(Delivery.broadcast_id == broadcast_id))
    return [UserId(uid) for uid in ids]


async def save_audience(session, job, ids: list) -> None:
    """Фиксирует адреса до первой отправки, исключая дубли почты."""
    channels = parse_channels(job.channel)
    emails = set()
    for start in range(0, len(ids), 2000):
        batch = ids[start : start + 2000]
        addresses = await get_broadcast_addresses(session, batch)
        rows = []
        for uid in batch:
            address = addresses.get(int(uid), {})
            tg = address.get("tg_id") if "bot" in channels else None
            email = address.get("email") if "email" in channels else None
            digest = email_key(email) if email else None
            if digest in emails:
                digest = None
            if digest:
                emails.add(digest)
            rows.append({
                "broadcast_id": job.id,
                "user_id": int(uid),
                "tg_id": tg,
                "email_hash": digest,
                "bot": "pending" if tg else None,
                "site": "pending" if "site" in channels else None,
                "email": "pending" if digest else None,
            })
        await session.execute(insert(Delivery.__table__), rows)


class DeliveryJournal:
    """Отмечает внешние запросы до отправки и не повторяет неподтверждённые."""

    def __init__(self, run, maker) -> None:
        self.run = run
        self.maker = maker
        self.failed = False

    async def pending(self) -> dict:
        """Загружает незавершённые доставки и сведения о блокировках."""
        async with self.maker() as session:
            rows = await session.scalars(select(Delivery).where(Delivery.broadcast_id == self.run.run_id))
            return {row.user_id: row for row in rows}

    async def _change(self, session, uid, channel, previous, state, *, starting=False):
        """Сверяет статус адресата и номер запуска атомарно."""
        column = getattr(Delivery, channel)
        query = update(Delivery).where(
            Delivery.broadcast_id == self.run.run_id, Delivery.user_id == uid, column == previous
        )
        if starting:
            query = query.where(select(Job.id).where(*_owned(self.run)).exists())
        result = await session.execute(query.values({column: state}).execution_options(synchronize_session=False))
        if starting and not result.rowcount and not await session.scalar(select(Job.id).where(*_owned(self.run))):
            self.run.stop_event.set()
        return bool(result.rowcount)

    async def change(self, uid, channel, state, *, starting=False, session=None):
        """Фиксирует внешнюю отправку отдельно, уведомление сайта вместе с записью."""
        previous = "pending" if starting else "sending"
        try:
            if session is not None:
                return await self._change(session, uid, channel, previous, state, starting=starting)
            async with self.maker() as db:
                changed = await self._change(db, uid, channel, previous, state, starting=starting)
                await db.commit()
                return changed
        except Exception:
            self.failed = True
            self.run.stop_event.set()
            raise

    async def totals(self, stats: dict) -> None:
        """Суммирует результат всех запусков одной рассылки."""
        async with self.maker() as session:
            counts = {}
            for channel in ("bot", "site", "email"):
                col = getattr(Delivery, channel)
                counts[channel] = dict(
                    (
                        await session.execute(
                            select(col, func.count()).where(Delivery.broadcast_id == self.run.run_id).group_by(col)
                        )
                    ).all()
                )
        bot = counts["bot"]
        sent = bot.get("ok", 0)
        failed = bot.get("fail", 0) + bot.get("blocked", 0)
        stats.update(
            success_count=sent,
            total_sent=sent,
            failed_count=failed,
            blocked_users=bot.get("blocked", 0),
            processed_count=sent + failed,
            unsent_count=bot.get("pending", 0),
            total_messages=sum(bot.values()),
            uncertain_count=sum(values.get("sending", 0) for values in counts.values()),
        )
        if "web_sent" in stats:
            stats["web_sent"] = counts["site"].get("ok", 0)
        if "email_sent" in stats:
            stats["email_sent"] = counts["email"].get("ok", 0)
            stats["email_failed"] = counts["email"].get("fail", 0)
