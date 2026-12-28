import asyncio

from contextlib import aclosing

from core.settings.remnawave_config import is_auto_maintenance_enabled
from core.settings.runtime_sync import maybe_sync_runtime_configs
from logger import logger


async def _enabled_panels() -> set[str]:
    """Собирает уникальные адреса включённых панелей."""
    from database import async_session_maker, get_servers

    async with async_session_maker() as session:
        clusters = await get_servers(session)
    return {
        url
        for servers in clusters.values()
        for server in servers
        if server.get("panel_type") == "remnawave" and server.get("enabled")
        if (url := (server.get("api_url") or "").strip().rstrip("/"))
    }


async def _reachable(url: str) -> bool:
    """Проверяет доступ к API с ограничением времени на вход и запрос."""
    from panels.remnawave import RemnawaveAPI
    from settings.config import REMNAWAVE_LOGIN, REMNAWAVE_PASSWORD

    try:
        async with asyncio.timeout(10), aclosing(RemnawaveAPI(url)) as api:
            return await api.login(REMNAWAVE_LOGIN, REMNAWAVE_PASSWORD) and await api.check_api_access()
    except Exception as error:
        logger.warning("[Remnawave] Проверка доступности панели не удалась ({})", type(error).__name__)
        return False


class PanelMonitor:
    """Управляет автоматическим техрежимом в процессе Telegram-бота."""

    def __init__(self) -> None:
        self._failures = 0
        self._task: asyncio.Task | None = None

    @property
    def active(self) -> bool:
        """Возвращает состояние автоматической блокировки."""
        return is_auto_maintenance_enabled() and self._failures >= 2

    def reset(self) -> None:
        """Снимает автоматическую блокировку и сбрасывает счётчик."""
        self._failures = 0

    async def check(self) -> None:
        """Обновляет состояние по результату одной проверки всех панелей."""
        if not is_auto_maintenance_enabled():
            self.reset()
            return
        panels = await _enabled_panels()
        was_active = self.active
        if not panels or any(await asyncio.gather(*(_reachable(url) for url in panels))):
            self.reset()
        elif is_auto_maintenance_enabled():
            self._failures += 1
        if self.active != was_active:
            logger.warning("[Remnawave] Автоматический техрежим {}", "включён" if self.active else "снят")

    async def _run(self) -> None:
        """Проверяет панели независимо от входящих сообщений и мониторинга нод."""
        loop = asyncio.get_running_loop()
        while True:
            started = loop.time()
            try:
                await maybe_sync_runtime_configs()
            except Exception:
                logger.exception("[Remnawave] Не удалось синхронизировать настройки")
            try:
                await self.check()
            except Exception:
                logger.exception("[Remnawave] Не удалось выполнить проверку связи с панелями")
            await asyncio.sleep(max(1, started + 30 - loop.time()))

    async def start(self) -> None:
        """Запускает один цикл при старте диспетчера."""
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name="remnawave_availability")

    async def stop(self) -> None:
        """Останавливает проверку вместе с диспетчером."""
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        self.reset()


panel_monitor = PanelMonitor()
