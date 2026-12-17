import asyncio
import os
import signal

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress


@asynccontextmanager
async def managed_child(
    command: list[str], *, cwd: str | None = None, env: dict[str, str] | None = None
) -> AsyncIterator[asyncio.subprocess.Process]:
    """Останавливает дочерний процесс и дожидается его завершения даже при отмене."""
    own_group = os.name == "posix"
    process = await asyncio.create_subprocess_exec(*command, cwd=cwd, env=env, start_new_session=own_group)
    try:
        yield process
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.terminate()
            try:
                await asyncio.wait_for(process.wait(), timeout=5)
            except (TimeoutError, asyncio.CancelledError) as error:
                with suppress(ProcessLookupError):
                    if own_group:
                        os.killpg(process.pid, signal.SIGKILL)
                    else:
                        process.kill()
                await process.wait()
                if isinstance(error, asyncio.CancelledError):
                    raise
