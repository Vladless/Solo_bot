import fcntl
import json
import os
import shutil
import tempfile
import zipfile

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from logger import logger


PACKS_DIR = Path("static/web_packs")
MANIFEST_NAME = "manifest.json"
PACK_ID_MAX_LEN = 64
PACK_DOWNLOAD_TIMEOUT_SEC = 30.0
HOST_API_VERSION = 20
HOST_API_MIN_VERSION = 14
PACK_VERSION_CACHE_TTL_SEC = 300.0
_PACK_VERSION_CACHE: dict[str, tuple[float, str]] = {}


@dataclass
class PackInstallResult:
    """Итог установки пака: что поставили и почему отказали."""

    ok: bool
    pack_id: str = ""
    version: str = ""
    error: str = ""


def packs_dir() -> Path:
    PACKS_DIR.mkdir(parents=True, exist_ok=True)
    return PACKS_DIR


def is_safe_pack_id(value: str) -> bool:
    """Идентификатор пака становится именем каталога — пускаем только безопасные."""
    raw = (value or "").strip()
    if not raw or len(raw) > PACK_ID_MAX_LEN:
        return False
    return all(ch.isalnum() or ch in "-_" for ch in raw)


def read_manifest(path: Path) -> dict | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        logger.warning("[Site:Packs] Описание набора {} не читается: {}", path, e)
        return None
    if not isinstance(data, dict):
        return None
    pack_id = str(data.get("id") or "").strip()
    entry = str(data.get("entry") or "").strip()
    elements = data.get("elements")
    seed = str(data.get("seed") or "").strip()
    has_blocks = bool(entry) and isinstance(elements, list) and bool(elements)
    if not is_safe_pack_id(pack_id) or not (has_blocks or seed):
        logger.warning("[Site:Packs] Описание набора {} неполное, набор пропущен", path)
        return None
    return data


def _installed_manifests() -> Iterator[tuple[Path, dict]]:
    """Читает манифесты из каталогов, по которым сайт загружает наборы."""
    for pack_path in sorted(packs_dir().iterdir()):
        if not pack_path.is_dir() or not is_safe_pack_id(pack_path.name):
            continue
        manifest = read_manifest(pack_path / MANIFEST_NAME)
        if manifest and str(manifest["id"]).strip() == pack_path.name:
            yield pack_path, manifest


def list_installed_packs(base_url: str = "/api/web/packs/files") -> list[dict]:
    """Манифесты установленных паков со ссылкой на бандл в origin бота."""
    result: list[dict] = []
    for pack_path, manifest in _installed_manifests():
        pack_id = pack_path.name
        entry = str(manifest.get("entry") or "").strip().lstrip("/")
        if not entry:
            continue
        if not (pack_path / entry).exists():
            logger.warning("[Site:Packs] У набора {} нет файла {}, набор пропущен", pack_id, entry)
            continue
        manifest["entry"] = f"{base_url.rstrip('/')}/{pack_id}/{entry}"
        result.append(manifest)
    return result


def installed_pack_version(pack_id: str) -> str:
    """Версия установленного пака из его манифеста. Пустая строка — пак не стоит."""
    if not is_safe_pack_id(pack_id):
        return ""
    manifest = read_manifest(packs_dir() / pack_id / MANIFEST_NAME)
    if manifest is None:
        return ""
    return str(manifest.get("version") or "").strip()


def pack_frame_sources(pack_id: str) -> list[str]:
    """Читает адреса встраиваемых форм из манифеста выбранного набора."""
    if not is_safe_pack_id(pack_id):
        return []
    manifest = read_manifest(PACKS_DIR / pack_id / MANIFEST_NAME)
    if manifest is None or manifest.get("id") != pack_id:
        return []
    sources = manifest.get("frameSources")
    if not isinstance(sources, list):
        return []
    return [source for source in sources if isinstance(source, str)]


def load_pack_seed(pack_id: str) -> dict | None:
    """Дизайн набора из установленного пака: страницы, темы и flow приезжают вместе с блоками."""
    if not is_safe_pack_id(pack_id):
        return None
    manifest = read_manifest(packs_dir() / pack_id / MANIFEST_NAME)
    if manifest is None:
        return None
    seed_name = str(manifest.get("seed") or "seed.json").strip().lstrip("/")
    if not seed_name:
        return None
    seed_path = packs_dir() / pack_id / seed_name
    if not seed_path.exists():
        return None
    try:
        data = json.loads(seed_path.read_text(encoding="utf-8"))
    except Exception as e:
        logger.warning("[Site:Packs] Заготовка страниц набора {} не читается: {}", pack_id, e)
        return None
    return data if isinstance(data, dict) else None


def installed_pack_has_blocks(pack_id: str) -> bool:
    """Правда, если у установленного набора есть блоки, а не только заготовка страниц."""
    if not is_safe_pack_id(pack_id):
        return False
    manifest = read_manifest(packs_dir() / pack_id / MANIFEST_NAME)
    if manifest is None:
        return False
    elements = manifest.get("elements")
    entry = str(manifest.get("entry") or "").strip()
    return bool(entry) and isinstance(elements, list) and len(elements) > 0


def installed_pack_block_types() -> dict[str, dict]:
    """Блоки установленных наборов по их манифестам: по ним видно, что дизайн держится на поставляемом наборе."""
    out: dict[str, dict] = {}
    for pack_path, manifest in _installed_manifests():
        elements = manifest.get("elements")
        types = [
            str(item.get("type") or "").strip()
            for item in (elements if isinstance(elements, list) else [])
            if isinstance(item, dict) and str(item.get("type") or "").strip()
        ]
        if not types:
            continue
        pack_id = pack_path.name
        out[pack_id] = {"name": str(manifest.get("name") or pack_id), "types": types}
    return out


def version_key(value: object) -> tuple[int, ...]:
    """Версия набора числами: «1.10.0» старше «1.9.3», а мусор считаем нулевой версией."""
    parts: list[int] = []
    for chunk in str(value or "").strip().split("."):
        digits = "".join(ch for ch in chunk if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts[:3])


def is_newer_version(candidate: object, installed: object) -> bool:
    """Правда, только если кандидат строго новее установленного: понижать версию сами не будем."""
    return version_key(candidate) > version_key(installed)


def _host_api_supported(required: object) -> bool:
    """Набор новее сайта ставить нельзя: его блоки всё равно не загрузятся, а рабочая копия будет затёрта."""
    try:
        value = int(required)
    except (TypeError, ValueError):
        return False
    return HOST_API_MIN_VERSION <= value <= HOST_API_VERSION


def _refuse_replacement(pack_id: str, incoming: dict) -> str | None:
    """Причина не трогать установленный набор: пришедший без блоков или старее того, что уже стоит."""
    current = read_manifest(packs_dir() / pack_id / MANIFEST_NAME)
    if current is None:
        return None
    current_elements = current.get("elements")
    current_has_blocks = (
        bool(str(current.get("entry") or "").strip())
        and isinstance(current_elements, list)
        and len(current_elements) > 0
    )
    incoming_elements = incoming.get("elements")
    incoming_has_blocks = (
        bool(str(incoming.get("entry") or "").strip())
        and isinstance(incoming_elements, list)
        and len(incoming_elements) > 0
    )
    if current_has_blocks and not incoming_has_blocks:
        return "установленный набор несёт блоки, а пришедший — только заготовку страниц"
    installed_version = current.get("version")
    if is_newer_version(installed_version, incoming.get("version")):
        return f"установлена версия {installed_version}, а пришла более старая {incoming.get('version')}"
    return None


@contextmanager
def _pack_write_lock(directory: Path) -> Iterator[None]:
    """Сериализует замену и удаление наборов между процессами."""
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def install_pack_from_zip(archive: Path, *, expected_pack_id: str | None = None) -> PackInstallResult:
    """Ставит пак из архива: манифест обязателен, чужие пути в архиве отсекаются."""
    if not archive.exists():
        return PackInstallResult(ok=False, error="архив не найден")

    try:
        with zipfile.ZipFile(archive) as zf:
            names = zf.namelist()
            if MANIFEST_NAME not in names:
                return PackInstallResult(ok=False, error="в архиве нет manifest.json")
            for name in names:
                target = Path(name)
                if target.is_absolute() or ".." in target.parts:
                    return PackInstallResult(ok=False, error=f"недопустимый путь в архиве: {name}")

            manifest = json.loads(zf.read(MANIFEST_NAME).decode("utf-8"))
            pack_id = str(manifest.get("id") or "").strip()
            if not is_safe_pack_id(pack_id):
                return PackInstallResult(ok=False, error="недопустимый id пака")
            if expected_pack_id is not None and pack_id != expected_pack_id:
                return PackInstallResult(
                    ok=False, pack_id=expected_pack_id, error="id в манифесте не совпал с запрошенным"
                )
            entry = str(manifest.get("entry") or "").strip().lstrip("/")
            seed = str(manifest.get("seed") or "").strip().lstrip("/")
            if entry and entry not in names:
                return PackInstallResult(ok=False, error="бандл из манифеста отсутствует в архиве")
            if seed and seed not in names:
                return PackInstallResult(ok=False, error="сид из манифеста отсутствует в архиве")
            assets = manifest.get("assets", [])
            if not isinstance(assets, list) or any(
                not isinstance(asset, str) or asset not in names or zf.getinfo(asset).is_dir() for asset in assets
            ):
                return PackInstallResult(ok=False, pack_id=pack_id, error="ресурс из манифеста отсутствует в архиве")
            if not entry and not seed:
                return PackInstallResult(ok=False, error="в манифесте нет ни бандла, ни сида")
            required = manifest.get("hostApiVersion")
            if entry and not _host_api_supported(required):
                return PackInstallResult(
                    ok=False,
                    pack_id=pack_id,
                    error=f"набор собран под версию сайта {required}, эта версия понимает {HOST_API_MIN_VERSION}-{HOST_API_VERSION}",
                )
            directory = packs_dir()
            destination = directory / pack_id
            with tempfile.TemporaryDirectory(dir=directory, prefix=".install-") as tmp:
                staged = Path(tmp) / "new"
                staged.mkdir()
                zf.extractall(staged)
                with _pack_write_lock(directory):
                    refusal = _refuse_replacement(pack_id, manifest)
                    if refusal:
                        logger.warning("[Site:Packs] Набор {} не заменён: {}", pack_id, refusal)
                        return PackInstallResult(ok=False, pack_id=pack_id, error=refusal)
                    previous = Path(f"{tmp}-previous") if destination.exists() else None
                    if previous is not None:
                        destination.rename(previous)
                    try:
                        staged.rename(destination)
                    except OSError:
                        if previous is not None:
                            previous.rename(destination)
                        raise
                if previous is not None:
                    try:
                        shutil.rmtree(previous)
                    except OSError as error:
                        logger.warning("[Site:Packs] Не удалось удалить предыдущую копию {}: {}", previous, error)
    except zipfile.BadZipFile:
        return PackInstallResult(ok=False, error="архив повреждён")
    except Exception as e:
        logger.error("[Site:Packs] Установка набора из {} не удалась: {}", archive, e)
        return PackInstallResult(ok=False, error=str(e))

    version = str(manifest.get("version") or "").strip()
    logger.info("[Site:Packs] Набор {} версии {} установлен", pack_id, version or "?")
    return PackInstallResult(ok=True, pack_id=pack_id, version=version)


async def download_and_install_pack(pack_id: str) -> PackInstallResult:
    """Ставит набор из источника. Архив попадает в каталог паков только после проверки."""
    from core.rpc import fetch_pack_payload

    if not is_safe_pack_id(pack_id):
        return PackInstallResult(ok=False, error="недопустимый id пака")

    payload, error = await fetch_pack_payload(pack_id, timeout=PACK_DOWNLOAD_TIMEOUT_SEC)
    if payload is None:
        logger.warning("[Site:Packs] Набор {} скачать не удалось: {}", pack_id, error)
        return PackInstallResult(ok=False, pack_id=pack_id, error=error)

    with tempfile.TemporaryDirectory() as tmp:
        archive = Path(tmp) / f"{pack_id}.zip"
        archive.write_bytes(payload)
        return install_pack_from_zip(archive, expected_pack_id=pack_id)


async def available_pack_version(pack_id: str, *, timeout: float = 5.0) -> str:
    """Возвращает версию доступного архива пака."""
    import io
    import time as _time

    from core.rpc import fetch_pack_payload

    clean = (pack_id or "").strip()
    cached = _PACK_VERSION_CACHE.get(clean)
    now = _time.monotonic()
    if cached and now - cached[0] < PACK_VERSION_CACHE_TTL_SEC:
        return cached[1]

    payload, error = await fetch_pack_payload(clean, timeout=timeout)
    if payload is None:
        logger.warning("[Site:Packs] Версию набора {} получить не удалось: {}", clean, error)
        return ""

    try:
        with zipfile.ZipFile(io.BytesIO(payload)) as zf:
            manifest = json.loads(zf.read(MANIFEST_NAME).decode("utf-8"))
        if not isinstance(manifest, dict) or str(manifest.get("id") or "").strip() != clean:
            return ""
        version = str(manifest.get("version") or "").strip()
    except Exception as e:
        logger.warning("[Site:Packs] Манифест набора {} не читается: {}", clean, e)
        return ""

    if version:
        _PACK_VERSION_CACHE[clean] = (now, version)
    return version


def remove_pack(pack_id: str) -> bool:
    """Удаляет установленный пак вместе с файлами."""
    if not is_safe_pack_id(pack_id):
        return False
    directory = packs_dir()
    destination = directory / pack_id.strip()
    with _pack_write_lock(directory):
        if not destination.is_dir():
            return False
        shutil.rmtree(destination)
    logger.info("[Site:Packs] Набор {} удалён", pack_id)
    return True
