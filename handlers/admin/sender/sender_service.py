import asyncio
import time

from collections import deque
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import InlineKeyboardMarkup
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from core.settings.modes_config import resolve_protect_content
from database import async_session_maker
from database.access.resolution import TelegramId, UserId, chat_id_for_user
from database.broadcast_delivery import DeliveryJournal, email_key
from database.broadcasts import get_broadcast_addresses
from database.db import isolated_sessionmaker
from handlers.admin.sender.sender_utils import get_recipient_emails, is_telegram_chat_id, parse_channels
from logger import logger
from services.broadcast_control import BroadcastRun, wait_broadcast_delay
from utils.telegram_delivery import log_telegram_delivery_error, unreachable_chat_reason


DEFAULT_MESSAGES_PER_SECOND = 25
MAX_RETRY_ATTEMPTS = 5


def run_broadcast_in_thread(
    api_token: str,
    tg_ids: list[int],
    text_message: str,
    photo: str | None,
    keyboard_data: dict | None,
    progress_cb: Callable[[int, int, int, int, int], None] | None = None,
    channel: str = "both",
    run: BroadcastRun | None = None,
) -> dict:
    """Запускает рассылку в отдельном цикле событий."""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    bot = None
    try:
        bot = Bot(
            token=api_token,
            default=DefaultBotProperties(parse_mode=ParseMode.HTML, protect_content=resolve_protect_content()),
        )
        keyboard = InlineKeyboardMarkup.model_validate(keyboard_data) if keyboard_data else None
        messages = [
            {
                **({"user_id": int(ref)} if isinstance(ref, UserId) else {"tg_id": int(ref)}),
                "text": text_message,
                "photo": photo,
                "keyboard": keyboard,
            }
            for ref in tg_ids
        ]

        async def on_progress(completed: int, total: int, sent: int, failed: int, pending: int) -> None:
            if progress_cb:
                progress_cb(completed, total, sent, failed, pending)

        async def execute() -> dict:
            async with isolated_sessionmaker() as sessionmaker:
                service = BroadcastService(
                    bot=bot,
                    session=None,
                    messages_per_second=DEFAULT_MESSAGES_PER_SECOND,
                    sessionmaker=sessionmaker,
                    run=run,
                )
                return await service.broadcast(
                    messages,
                    workers=5,
                    on_progress=on_progress,
                    progress_interval=2.0,
                    channel=channel,
                )

        return loop.run_until_complete(execute())
    finally:
        if bot is not None and bot.session is not None:
            try:
                loop.run_until_complete(bot.session.close())
            except Exception:
                pass
        loop.close()


def _keyboard_url(keyboard: Any) -> str | None:
    """Возвращает первую ссылку из клавиатуры рассылки."""
    rows = getattr(keyboard, "inline_keyboard", None)
    if not rows:
        return None
    for row in rows:
        for button in row or []:
            url = str(getattr(button, "url", "") or "").strip()
            if url.startswith(("http", "tg:")):
                return url
    return None


class BroadcastMessage:
    __slots__ = ("tg_id", "user_id", "text", "photo", "keyboard", "attempts", "retry_at", "attempt_started_at")

    def __init__(
        self, tg_id: int, text: str, photo: str | None = None, keyboard: Any = None, user_id: int | None = None
    ) -> None:
        self.tg_id = tg_id
        self.user_id = UserId(user_id) if user_id is not None else None
        self.text = text
        self.photo = photo
        self.keyboard = keyboard
        self.attempts = 0
        self.retry_at = 0.0
        self.attempt_started_at: datetime | None = None


class RateLimiter:
    def __init__(self, max_rate: int = DEFAULT_MESSAGES_PER_SECOND, window: float = 1.0) -> None:
        self.max_rate = max_rate
        self.window = window
        self.send_times = deque()
        self.lock = asyncio.Lock()

    def _clean_old_timestamps(self, current_time: float):
        cutoff_time = current_time - self.window
        while self.send_times and self.send_times[0] <= cutoff_time:
            self.send_times.popleft()

    async def acquire(self, run: BroadcastRun | None = None) -> bool:
        async with self.lock:
            while True:
                if run is not None and run.stop_event.is_set():
                    return False
                now = time.monotonic()

                self._clean_old_timestamps(now)

                if len(self.send_times) < self.max_rate:
                    self.send_times.append(now)
                    return True

                oldest_timestamp = self.send_times[0]
                time_to_wait = (oldest_timestamp + self.window) - now

                if time_to_wait > 0:
                    if await wait_broadcast_delay(run, time_to_wait + 0.001):
                        return False


class BroadcastService:
    def __init__(
        self,
        bot: Bot,
        session: AsyncSession | None = None,
        messages_per_second: int = DEFAULT_MESSAGES_PER_SECOND,
        max_attempts: int = MAX_RETRY_ATTEMPTS,
        sessionmaker: async_sessionmaker[AsyncSession] | None = None,
        run: BroadcastRun | None = None,
    ) -> None:
        self.bot = bot
        self.run = run
        self._session = session
        self._sessionmaker = sessionmaker or async_session_maker
        self.journal = DeliveryJournal(run, self._sessionmaker) if run and run.worker_token else None
        self.deliveries = {}
        self.rate_limiter = RateLimiter(max_rate=messages_per_second)
        self.max_attempts = max_attempts
        self.blocked_users: set[int] = set()
        self.blocked_user_pairs: set[tuple[UserId, int]] = set()
        self.blocked_observed_at: dict[int, datetime] = {}
        self.reachable_at: dict[int, datetime] = {}
        self._owner_check_lock = asyncio.Lock()
        self.queue: asyncio.Queue = asyncio.Queue()
        self.results: list[bool] = []
        self.total_sent = 0
        self.pending_retries = 0
        self._retry_tasks: set[asyncio.Task] = set()
        self._active_sends = 0
        self.start_time: float | None = None
        self.is_running = False
        self._bot_chat_url_cache: str | None = None

    def _stopped(self) -> bool:
        return self.run is not None and self.run.stop_event.is_set()

    async def _send_single_message(self, msg: BroadcastMessage) -> str:
        try:
            if not await self.rate_limiter.acquire(self.run):
                return "stopped"
            if self.journal and not await self.journal.change(msg.user_id, "bot", "sending", starting=True):
                return "stopped"
            if msg.user_id is not None:
                if self._session is not None:
                    async with self._owner_check_lock:
                        current_chat = await chat_id_for_user(self._session, msg.user_id)
                else:
                    async with self._sessionmaker() as session:
                        current_chat = await chat_id_for_user(session, msg.user_id)
                if current_chat != msg.tg_id:
                    logger.info(f"[Broadcast] Пропущен устаревший адрес получателя user_id={msg.user_id}")
                    return "fail"

            if self._stopped():
                if self.journal:
                    await self.journal.change(msg.user_id, "bot", "pending")
                return "stopped"
            msg.attempt_started_at = datetime.now(UTC)
            if msg.photo:
                await self.bot.send_photo(
                    chat_id=msg.tg_id,
                    photo=msg.photo,
                    caption=msg.text,
                    parse_mode="HTML",
                    reply_markup=msg.keyboard,
                )
            else:
                await self.bot.send_message(
                    chat_id=msg.tg_id,
                    text=msg.text,
                    parse_mode="HTML",
                    reply_markup=msg.keyboard,
                )

            previous = self.reachable_at.get(msg.tg_id)
            if previous is None or msg.attempt_started_at > previous:
                self.reachable_at[msg.tg_id] = msg.attempt_started_at
            return "ok"

        except TelegramRetryAfter as e:
            wait_seconds = max(0.0, float(e.retry_after))
            msg.attempts += 1
            msg.retry_at = time.monotonic() + wait_seconds
            logger.warning(
                f"⚠️ Flood control для {msg.tg_id}: повтор через {wait_seconds:.0f} сек "
                f"(попытка {msg.attempts}/{self.max_attempts})"
            )
            return "retry"

        except TelegramForbiddenError as error:
            reason = unreachable_chat_reason(error)
            if reason and is_telegram_chat_id(msg.tg_id):
                self._record_blocked(msg)
            log_telegram_delivery_error(error, msg.tg_id, msg.user_id, reason or "forbidden")
            return "fail"

        except TelegramBadRequest as e:
            reason = unreachable_chat_reason(e)
            if reason and is_telegram_chat_id(msg.tg_id):
                self._record_blocked(msg)
            log_telegram_delivery_error(e, msg.tg_id, msg.user_id, reason or "bad_request")
            return "fail"

        except Exception as e:
            log_telegram_delivery_error(e, msg.tg_id, msg.user_id, "unexpected")
            return "fail"

    def _record_blocked(self, msg: BroadcastMessage) -> None:
        observed_at = msg.attempt_started_at or datetime.now(UTC)
        previous = self.blocked_observed_at.get(msg.tg_id)
        if previous is None or observed_at > previous:
            self.blocked_observed_at[msg.tg_id] = observed_at
        self.blocked_users.add(msg.tg_id)
        if msg.user_id is not None:
            self.blocked_user_pairs.add((msg.user_id, msg.tg_id))

    async def _schedule_retry(self, msg: BroadcastMessage) -> None:
        try:
            wait = msg.retry_at - time.monotonic()
            if await wait_broadcast_delay(self.run, wait):
                return
            if self._stopped():
                return
            await self.queue.put(msg)
        except asyncio.CancelledError:
            if not self._stopped():
                self.results.append(False)
            raise
        except Exception as e:
            logger.error(f"❌ Ошибка retry-планировщика для {msg.tg_id}: {e}")
            self.results.append(False)
        finally:
            self.pending_retries -= 1

    async def _worker(self) -> None:
        while True:
            if self._stopped():
                while not self.queue.empty():
                    self.queue.get_nowait()
                    self.queue.task_done()
                return
            try:
                msg = await asyncio.wait_for(self.queue.get(), timeout=0.5)
            except TimeoutError:
                if not self.is_running:
                    return
                continue

            self._active_sends += 1
            try:
                result = await self._send_single_message(msg)

                if self.journal and not self.journal.failed:
                    state = result
                    if result == "retry":
                        state = "pending" if msg.attempts < self.max_attempts else "fail"
                    if result == "fail" and msg.tg_id in self.blocked_users:
                        state = "blocked"
                    if result != "stopped":
                        await self.journal.change(msg.user_id, "bot", state)
                if result == "ok":
                    self.total_sent += 1
                    self.results.append(True)
                elif result == "retry" and not self._stopped():
                    if msg.attempts < self.max_attempts:
                        try:
                            self.pending_retries += 1
                            task = asyncio.create_task(self._schedule_retry(msg))
                            self._retry_tasks.add(task)
                            task.add_done_callback(self._retry_tasks.discard)
                        except Exception as e:
                            self.pending_retries -= 1
                            logger.error(f"❌ Не удалось запланировать повтор для {msg.tg_id}: {e}")
                            self.results.append(False)
                    else:
                        logger.error(f"❌ Достигнут лимит попыток для {msg.tg_id} (после {msg.attempts} попыток)")
                        self.results.append(False)
                elif result not in ("retry", "stopped"):
                    self.results.append(False)

            except Exception as e:
                logger.error(f"❌ Ошибка в воркере рассылки: {e}")
                self.results.append(False)
            finally:
                self._active_sends -= 1
                self.queue.task_done()

    async def _save_blocked_users(self) -> None:
        if not self.blocked_users and not self.reachable_at:
            return
        from database.bans import save_blocked_recipients

        canonical_chats = {tg for _, tg in self.blocked_user_pairs}
        legacy_chats = sorted(self.blocked_users - canonical_chats)
        try:
            if self._session is not None:
                await save_blocked_recipients(
                    self._session,
                    legacy_chats,
                    sorted(self.blocked_user_pairs),
                    observed_at=self.blocked_observed_at,
                    reachable_at=self.reachable_at,
                )
            else:
                async with self._sessionmaker() as session:
                    await save_blocked_recipients(
                        session,
                        legacy_chats,
                        sorted(self.blocked_user_pairs),
                        observed_at=self.blocked_observed_at,
                        reachable_at=self.reachable_at,
                    )
                    await session.commit()
        except Exception as e:
            logger.error(f"❌ Ошибка при сохранении заблокированных пользователей: {e}")
            if self._session is not None:
                await self._session.rollback()

    async def _progress_loop(
        self,
        total: int,
        on_progress: Callable[[int, int, int, int, int], Awaitable[None]],
        interval: float,
        progress_every: int,
    ) -> None:
        """Периодически сообщает о ходе рассылки."""
        last_reported = 0
        last_emit_ts = time.time()
        force_interval = 30.0
        while self.is_running:
            if await wait_broadcast_delay(self.run, interval):
                break
            if not self.is_running:
                break
            completed = len(self.results)
            now = time.time()
            new_results = completed - last_reported
            if new_results < progress_every and (now - last_emit_ts) < force_interval:
                continue
            sent = self.total_sent
            failed = completed - sent
            pending = self.pending_retries
            try:
                await on_progress(completed, total, sent, failed, pending)
                last_reported = completed
                last_emit_ts = now
            except Exception as e:
                logger.debug(f"[Broadcast] Ошибка обновления прогресса: {e}")

    async def broadcast(
        self,
        messages: list[dict],
        workers: int = 20,
        on_progress: Callable[[int, int, int, int, int], Awaitable[None]] | None = None,
        progress_interval: float = 2.0,
        progress_every: int = 50,
        channel: str = "both",
    ) -> dict:
        channels = parse_channels(channel)
        send_to_bot = "bot" in channels
        send_to_site = "site" in channels
        send_to_email = "email" in channels
        user_ids = [int(message["user_id"]) for message in messages if message.get("user_id") is not None]
        if user_ids:
            if self._session is not None:
                addresses = await get_broadcast_addresses(self._session, user_ids)
            else:
                async with self._sessionmaker() as session:
                    addresses = await get_broadcast_addresses(session, user_ids)
            normalized = []
            for message in messages:
                user_id = message.get("user_id")
                if user_id is None:
                    normalized.append(message)
                elif int(user_id) in addresses:
                    normalized.append({**message, "tg_id": addresses[int(user_id)]["tg_id"]})
            messages = normalized
        self.is_running = True
        self.start_time = time.time()
        self.results = []
        self.total_sent = 0
        self.blocked_users = set()
        self.blocked_user_pairs = set()
        self.blocked_observed_at = {}
        self.reachable_at = {}
        self.pending_retries = 0

        if self.journal:
            self.deliveries = await self.journal.pending()
            self.blocked_users.update(row.tg_id for row in self.deliveries.values() if row.bot == "blocked")
        bot_recipient_count = 0
        if send_to_bot:
            for msg_data in messages:
                tg_id = msg_data["tg_id"]
                if self.journal:
                    row = self.deliveries.get(msg_data["user_id"])
                    if not row or row.bot != "pending":
                        continue
                    tg_id = row.tg_id
                if not is_telegram_chat_id(tg_id):
                    continue
                bot_recipient_count += 1
                msg = BroadcastMessage(
                    tg_id=tg_id,
                    text=msg_data["text"],
                    photo=msg_data.get("photo"),
                    keyboard=msg_data.get("keyboard"),
                    user_id=msg_data.get("user_id"),
                )
                await self.queue.put(msg)

        total = bot_recipient_count if send_to_bot else 0
        logger.info(
            f"📤 Начата рассылка channel={channel} на {len(messages)} получателей "
            f"(TG: {bot_recipient_count}) с {workers} воркерами "
            f"(rate={self.rate_limiter.max_rate}/сек, max_attempts={self.max_attempts})"
        )

        progress_task: asyncio.Task | None = None
        if on_progress and total > 0:
            progress_task = asyncio.create_task(
                self._progress_loop(total, on_progress, progress_interval, max(1, progress_every)),
            )

        worker_tasks = [asyncio.create_task(self._worker()) for _ in range(workers)] if send_to_bot else []

        try:
            if send_to_bot:
                while True:
                    await self.queue.join()
                    if self._stopped() or (self.pending_retries <= 0 and self.queue.empty() and not self._active_sends):
                        break
                    await wait_broadcast_delay(self.run, 0.05)
        finally:
            self.is_running = False
            if progress_task is not None:
                progress_task.cancel()
                await asyncio.gather(progress_task, return_exceptions=True)
            for task in [*worker_tasks, *self._retry_tasks]:
                task.cancel()
            await asyncio.gather(*worker_tasks, *self._retry_tasks, return_exceptions=True)
            self.pending_retries = 0

        if on_progress and total > 0:
            completed = len(self.results)
            try:
                await on_progress(completed, total, self.total_sent, completed - self.total_sent, 0)
            except Exception as e:
                logger.debug(f"[Broadcast] Финальное обновление прогресса: {e}")

        if self._session is not None:
            await self._save_blocked_users()

        end_time = time.time()
        total_duration = end_time - self.start_time
        success_count = sum(1 for r in self.results if r)
        avg_speed = self.total_sent / total_duration if total_duration > 0 else 0

        stats = {
            "total_duration": total_duration,
            "total_sent": self.total_sent,
            "success_count": success_count,
            "failed_count": len(self.results) - success_count,
            "avg_speed": avg_speed,
            "total_messages": len(messages),
            "blocked_users": len(self.blocked_users),
            "blocked_user_ids": list(self.blocked_users),
            "blocked_user_pairs": [(int(uid), tg) for uid, tg in self.blocked_user_pairs],
            "blocked_observed_at": {str(tg): stamp.isoformat() for tg, stamp in self.blocked_observed_at.items()},
            "reachable_at": {str(tg): stamp.isoformat() for tg, stamp in self.reachable_at.items()},
            "stopped": self._stopped(),
            "processed_count": len(self.results),
            "unsent_count": max(0, bot_recipient_count - len(self.results)),
        }

        logger.info(
            f"✅ Рассылка завершена: {success_count}/{bot_recipient_count or len(messages)} успешно, "
            f"скорость: {avg_speed:.1f} сообщений/сек, время: {total_duration:.1f} сек"
        )

        if send_to_site and not self._stopped():
            stats["web_sent"] = await self._create_web_notifications(messages, run=self.run)

        if send_to_email and not self._stopped():
            email_sent, email_failed = await self._send_emails(messages, run=self.run)
            stats["email_sent"] = email_sent
            stats["email_failed"] = email_failed

        stats["stopped"] = self._stopped()
        stats["total_duration"] = time.time() - self.start_time
        stats["avg_speed"] = self.total_sent / stats["total_duration"] if stats["total_duration"] > 0 else 0
        if self.journal:
            if self.journal.failed:
                raise RuntimeError("Не удалось сохранить ход рассылки")
            await self.journal.totals(stats)
        return stats

    async def _send_emails(self, messages: list[dict], *, run=None) -> tuple[int, int]:
        """Рассылает письмо на почту получателям, у кого привязан email."""
        if not messages:
            return (0, 0)
        try:
            from mail.smtp import _load_email_config, build_broadcast_email, send_broadcast_email, smtp_configured

            if not smtp_configured():
                logger.warning("[Broadcast] Канал 'почта' выбран, но SMTP не настроен")
                return (0, 0)

            tg_ids = [m["tg_id"] for m in messages if m.get("user_id") is None and m.get("tg_id")]
            user_ids = [int(m["user_id"]) for m in messages if m.get("user_id") is not None]
            if self._session is not None:
                email_map = await get_recipient_emails(self._session, tg_ids)
                addresses = await get_broadcast_addresses(self._session, user_ids)
                config = await _load_email_config(self._session)
            else:
                async with self._sessionmaker() as session:
                    email_map = await get_recipient_emails(session, tg_ids)
                    addresses = await get_broadcast_addresses(session, user_ids)
                    config = await _load_email_config(session)

            emails = sorted(
                set(email_map.values()) | {address["email"] for address in addresses.values() if address["email"]}
            )
            email_owners = {}
            if self.journal:
                for uid, address in addresses.items():
                    row = self.deliveries.get(uid)
                    addr = address.get("email")
                    if addr and row and row.email == "pending" and row.email_hash == email_key(addr):
                        email_owners[addr] = uid
                emails = sorted(email_owners)
            if not emails:
                return (0, 0)

            text = messages[0].get("text", "")
            image_url = None
            photo_id = messages[0].get("photo")
            if photo_id and self.bot is not None:
                try:
                    from utils.web_media import host_telegram_photo

                    image_url = await host_telegram_photo(self.bot, photo_id)
                except Exception:
                    image_url = None

            subject, html_body, text_body = build_broadcast_email(text, image_url, config=config)

            sent = 0
            failed = 0
            semaphore = asyncio.Semaphore(5)

            async def _send_one(addr: str) -> None:
                nonlocal sent, failed
                async with semaphore:
                    if run is not None and run.stop_event.is_set():
                        return
                    if self.journal and not await self.journal.change(
                        email_owners[addr], "email", "sending", starting=True
                    ):
                        return
                    try:
                        await send_broadcast_email(addr, subject, html_body, text_body, config=config)
                        sent += 1
                        state = "ok"
                    except Exception as exc:
                        state = "fail"
                        failed += 1
                        logger.warning(f"[Broadcast] Письмо на {addr} не отправлено: {exc}")

                    if self.journal:
                        await self.journal.change(email_owners[addr], "email", state)

            await asyncio.gather(*[_send_one(addr) for addr in emails])
            logger.info(f"📧 Email-рассылка завершена: отправлено {sent}, ошибок {failed}")
            return (sent, failed)
        except Exception as e:
            logger.warning(f"[Broadcast] Ошибка email-рассылки: {e}")
            return (0, 0)

    async def _bot_chat_url(self) -> str | None:
        """Возвращает ссылку на чат с ботом."""
        if self.bot is None:
            return None
        if self._bot_chat_url_cache is not None:
            return self._bot_chat_url_cache or None
        try:
            me = await self.bot.get_me()
            username = (me.username or "").strip()
        except Exception as e:
            logger.warning(f"[Broadcast] Не удалось получить username бота: {e}")
            username = ""
        self._bot_chat_url_cache = f"https://t.me/{username}" if username else ""
        return self._bot_chat_url_cache or None

    async def _create_web_notifications(self, messages: list[dict], *, run=None) -> int:
        """Создаёт web-уведомления для всех получателей рассылки."""
        if not messages:
            return 0
        sent = 0
        try:
            from database.web_notifications import notify_web

            text = messages[0].get("text", "")
            import re

            clean = re.sub(r"<[^>]+>", "", text).strip()
            lines = clean.split("\n", 1)
            title = (lines[0][:120] + "…") if len(lines[0]) > 120 else lines[0]
            body = lines[1].strip() if len(lines) > 1 else ""
            if len(body) > 4000:
                body = body[:4000] + "…"

            image_url = None
            photo_id = messages[0].get("photo")
            if photo_id and self.bot is not None:
                from utils.web_media import host_telegram_photo

                image_url = await host_telegram_photo(self.bot, photo_id)

            notif_data: dict[str, str] = {}
            if image_url:
                notif_data["image_url"] = image_url
            full_post_url = _keyboard_url(messages[0].get("keyboard")) or await self._bot_chat_url()
            if full_post_url:
                notif_data["href"] = full_post_url

            session = self._session
            if session is None:
                async with self._sessionmaker() as session:
                    for msg in messages:
                        if run is not None and run.stop_event.is_set():
                            break
                        tg_id = msg.get("tg_id")
                        user_id = msg.get("user_id")
                        ref = UserId(user_id) if user_id is not None else TelegramId(tg_id) if tg_id else None
                        if ref is not None and tg_id not in self.blocked_users:
                            if self.journal:
                                row = self.deliveries.get(user_id)
                                if (
                                    not row
                                    or row.site != "pending"
                                    or not await self.journal.change(
                                        user_id, "site", "sending", starting=True, session=session
                                    )
                                ):
                                    continue
                            notification = await notify_web(
                                session,
                                user_ref=ref,
                                type="broadcast",
                                title=title,
                                message=body,
                                data=notif_data or None,
                            )
                            if self.journal:
                                await self.journal.change(
                                    user_id, "site", "ok" if notification else "fail", session=session
                                )
                                await session.commit()
                            if notification is not None:
                                sent += 1
                    await session.commit()
            else:
                for msg in messages:
                    if run is not None and run.stop_event.is_set():
                        break
                    tg_id = msg.get("tg_id")
                    user_id = msg.get("user_id")
                    ref = UserId(user_id) if user_id is not None else TelegramId(tg_id) if tg_id else None
                    if ref is not None and tg_id not in self.blocked_users:
                        notification = await notify_web(
                            session,
                            user_ref=ref,
                            type="broadcast",
                            title=title,
                            message=body,
                            data=notif_data or None,
                        )
                        if notification is not None:
                            sent += 1
        except Exception as e:
            logger.warning(f"[Broadcast] Ошибка создания web-уведомлений: {e}")
            if self._session is None:
                sent = 0
        return sent
