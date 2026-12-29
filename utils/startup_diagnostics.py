import re
import sys
import traceback
import warnings


warnings.filterwarnings(
    "ignore",
    message=r'.*Field "model_custom_emoji_id" in UniqueGiftColors has conflict with protected namespace',
    category=UserWarning,
)
warnings.filterwarnings(
    "ignore",
    message=r".*resource_tracker: There appear to be \d+ leaked semaphore",
    category=UserWarning,
    module="multiprocessing.resource_tracker",
)


def _sanitize_traceback(text: str) -> str:
    """Очищает traceback от обфускации и длинных строк."""
    if not text:
        return text
    cleaned = re.sub(r"(?:\\x[0-9a-fA-F]{2}){20,}", "[...]", text)
    cleaned = re.sub(r"\\x[0-9a-fA-F]{2}", "", cleaned)
    lines = cleaned.split("\n")
    result = []
    max_line_len = 120
    for line in lines:
        if len(line) > max_line_len:
            if re.match(r"^[\s\^\*]+$", line):
                result.append("  [...]")
            else:
                result.append(line[:max_line_len] + "...")
        else:
            result.append(line)
    return "\n".join(result).strip()


def _excepthook(etype, value, tb) -> None:
    """Выводит очищенный стек исключения."""
    lines = traceback.format_exception(etype, value, tb)
    sys.stderr.write(_sanitize_traceback("".join(lines)) + "\n")
    sys.stderr.flush()


def _install_traceback_hooks() -> None:
    """Устанавливает очистку стека один раз при загрузке приложения."""
    if getattr(traceback.format_exception, "__module__", None) != __name__:
        format_exception = traceback.format_exception
        format_exc = traceback.format_exc

        def _patched_format_exception(*args: object, **kwargs: object) -> list[str]:
            return [_sanitize_traceback("".join(format_exception(*args, **kwargs)))]

        def _patched_format_exc(limit=None, chain=True) -> str:
            return _sanitize_traceback(format_exc(limit=limit, chain=chain))

        traceback.format_exception = _patched_format_exception
        traceback.format_exc = _patched_format_exc
    sys.excepthook = _excepthook


_install_traceback_hooks()
