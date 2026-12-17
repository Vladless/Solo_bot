import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import tempfile
import time
import zipfile

from collections.abc import Iterator, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import BinaryIO

from logger import logger

from .external_widgets import external_widget_sources
from .navigation import is_screen_identifier
from .pack_archive import (
    HOST_API_MIN_VERSION,
    HOST_API_VERSION,
    MANIFEST_NAME,
    PACK_ID_MAX_LEN,
    _block_types,
    _has_runtime,
    _host_api_supported,
    _interface_only,
    check_pack_archive,
    is_safe_pack_id,
)
from .pack_settings import validate_settings_update
from .pack_state import validate_state_update


PACKS_DIR = Path("static/web_packs")
PACK_DOWNLOAD_TIMEOUT_SEC = 30.0
PACK_PREPARE_TTL_SEC = 30 * 60
_PREPARED_TOKEN = re.compile(r"[0-9a-f]{64}")
PACK_VERSION_CACHE_TTL_SEC = 300.0
_PACK_VERSION_CACHE: dict[str, tuple[float, str]] = {}


@dataclass
class PackInstallResult:
    """Итог установки пака: что поставили и почему отказали."""

    ok: bool
    pack_id: str = ""
    version: str = ""
    error: str = ""
    token: str = ""
    manifest: dict | None = None


class PackRevisionConflictError(Exception):
    """Установленная сборка изменилась во время операции."""


def packs_dir() -> Path:
    PACKS_DIR.mkdir(parents=True, exist_ok=True)
    return PACKS_DIR


def _declares_blocks(manifest: dict) -> bool:
    """Распознаёт старые манифесты с бандлом и непустым списком блоков."""
    elements = manifest.get("elements")
    return bool(str(manifest.get("entry") or "").strip()) and isinstance(elements, list) and bool(elements)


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
    seed = str(data.get("seed") or "").strip()
    if not is_safe_pack_id(pack_id) or not (seed or _declares_blocks(data) or _interface_only(data)):
        logger.warning("[Site:Packs] Описание набора {} неполное, набор пропущен", path)
        return None
    return data


def _installed_manifests() -> Iterator[tuple[Path, dict]]:
    """Читает манифесты из каталогов, по которым сайт загружает наборы."""
    if not PACKS_DIR.is_dir():
        return
    for pack_path in sorted(PACKS_DIR.iterdir()):
        if not pack_path.is_dir() or not is_safe_pack_id(pack_path.name):
            continue
        manifest = read_manifest(pack_path / MANIFEST_NAME)
        if manifest and str(manifest["id"]).strip() == pack_path.name:
            yield pack_path, manifest


def list_installed_packs(base_url: str = "/api/web/packs/files", *, include_revision: bool = False) -> list[dict]:
    """Манифесты установленных паков со ссылкой на бандл в origin бота."""
    result: list[dict] = []
    with _pack_lock(packs_dir(), shared=True) if include_revision else nullcontext():
        for pack_path, manifest in _installed_manifests():
            pack_id = pack_path.name
            entry = str(manifest.get("entry") or "").strip().lstrip("/")
            if not entry:
                continue
            if not (pack_path / entry).exists():
                logger.warning("[Site:Packs] У набора {} нет файла {}, набор пропущен", pack_id, entry)
                continue
            manifest["entry"] = f"{base_url.rstrip('/')}/{pack_id}/{entry}"
            if include_revision:
                _set_installation_urls(manifest, pack_id)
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


def _installed_widgets(pack_id: str) -> dict[str, str]:
    """Разрешает только адреса из установленной исполняемой сборки."""
    root = PACKS_DIR / pack_id
    try:
        manifest = read_manifest(root / MANIFEST_NAME)
        if not manifest or manifest.get("id") != pack_id or not _has_runtime(manifest):
            return {}
        if not _host_api_supported(manifest.get("hostApiVersion")):
            return {}
        sources = external_widget_sources(manifest)
        if not sources:
            return {}
        entry = root / manifest["entry"].strip().lstrip("/")
        if not entry.is_file() or not entry.resolve().is_relative_to(root.resolve()):
            return {}
        return sources
    except (OSError, RuntimeError, ValueError):
        return {}


def published_widget_sources(references: list[str], frame_sources: Sequence[str] = ()) -> list[str]:
    """Сверяет опубликованные ссылки с манифестами под общей блокировкой."""
    if not references or not PACKS_DIR.is_dir():
        return []
    inherited = set(frame_sources[:8])
    sources = []
    catalogs = {}
    with _pack_lock(PACKS_DIR, shared=True):
        for ref in references:
            if not isinstance(ref, str):
                continue
            owner, _, name = ref.partition(":")
            if not is_screen_identifier(owner) or not is_screen_identifier(name):
                continue
            if owner not in catalogs:
                catalogs[owner] = _installed_widgets(owner)
            source = catalogs[owner].get(name)
            if source and source not in inherited and source not in sources:
                sources.append(source)
                if len(sources) == 8:
                    break
    return sources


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
    """Проверяет наличие блоков в установленном наборе."""
    if not is_safe_pack_id(pack_id):
        return False
    manifest = read_manifest(packs_dir() / pack_id / MANIFEST_NAME)
    return manifest is not None and _declares_blocks(manifest)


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


def _refuse_replacement(current: dict | None, incoming: dict, *, restoring: bool = False) -> tuple[str, str] | None:
    """Предотвращает потерю блоков, интерфейса и непреднамеренную установку старой версии."""
    try:
        validate_settings_update(current, incoming, restoring=restoring)
    except ValueError as exc:
        return "settings_conflict", str(exc)
    try:
        validate_state_update(current, incoming, restoring=restoring)
    except ValueError as exc:
        return "state_conflict", str(exc)
    if current is None:
        return None
    if _interface_only(current) and not _has_runtime(incoming):
        return "interface_removed", "установленный набор содержит интерфейс, а пришедший — только заготовку страниц"
    if _declares_blocks(current) and not _declares_blocks(incoming):
        if not _interface_only(incoming):
            return "blocks_removed", "установленный набор несёт блоки, а пришедший — только заготовку страниц"
        if not restoring:
            return "blocks_removed", "нельзя заменить набор с блоками на набор только с интерфейсом"
    installed_version = current.get("version")
    if not restoring and is_newer_version(installed_version, incoming.get("version")):
        return "downgrade", f"установлена версия {installed_version}, а пришла более старая {incoming.get('version')}"
    return None


@contextmanager
def _pack_lock(directory: Path, *, shared: bool = False) -> Iterator[None]:
    """Согласует чтение и замену сборок между процессами."""
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def _file_revision(path: Path) -> str:
    try:
        info = path.stat(follow_symlinks=False)
    except FileNotFoundError:
        return ""
    return f"{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_ctime_ns}"


def installed_pack_revision(pack_id: str) -> str:
    """Идентификатор текущей установки, включая переустановку той же версии."""
    if not is_safe_pack_id(pack_id):
        return ""
    folder = PACKS_DIR / pack_id.strip()
    identity = f"{_file_revision(folder)}:{_file_revision(folder / MANIFEST_NAME)}"
    return hashlib.sha256(identity.encode()).hexdigest()[:32]


def _set_installation_urls(manifest: dict, pack_id: str) -> None:
    """Привязывает адреса ресурсов к текущей установке под блокировкой."""
    revision = installed_pack_revision(pack_id)
    manifest["installRevision"] = revision
    manifest["assetBase"] = f"/api/web/packs/assets/{pack_id}/{revision}/"


def open_installed_asset(pack_id: str, revision: str, path: str) -> BinaryIO | None:
    """Открывает файл до снятия блокировки, сохраняя содержимое при замене сборки."""
    if not is_safe_pack_id(pack_id) or pack_id != pack_id.strip() or not re.fullmatch(r"[a-f0-9]{32}", revision):
        return None
    parts = [part for part in path.split("/") if part]
    if (
        not parts
        or len(parts) > 64
        or any(part in {".", ".."} for part in parts)
        or "\\" in path
        or "\x00" in path
        or PureWindowsPath(*parts).drive
    ):
        return None
    try:
        with _pack_lock(PACKS_DIR, shared=True):
            folder = PACKS_DIR.resolve(strict=True) / pack_id
            descriptor = folder / MANIFEST_NAME
            if folder.is_symlink() or descriptor.is_symlink() or not descriptor.is_file():
                return None
            if installed_pack_revision(pack_id) != revision:
                return None
            manifest = read_manifest(descriptor)
            if not manifest or str(manifest["id"]).strip() != pack_id:
                return None
            asset = folder.joinpath(*parts)
            if asset.resolve(strict=True) != asset or not asset.is_file():
                return None
            return asset.open("rb")
    except (OSError, RuntimeError):
        return None


def _prepared_revision(staged: Path, revision: str) -> str:
    """Привязывает загрузку к старой установке и файлам проверяемой сборки."""
    digest = hashlib.sha256(revision.encode())
    for path in sorted(staged.rglob("*")):
        digest.update(os.fsencode(path.relative_to(staged)))
        digest.update(b"\0")
        digest.update(_file_revision(path).encode())
        digest.update(b"\0")
    return digest.hexdigest()[:32]


def _type_conflict(pack_id: str, incoming: dict) -> str | None:
    types = _block_types(incoming)
    if types:
        for installed in list_installed_packs():
            owner = str(installed["id"]).strip()
            if owner == pack_id:
                continue
            shared = types & _block_types(installed)
            if shared:
                return f"Набор «{pack_id}» не установлен. Тип блока «{min(shared)}» уже занят набором «{owner}»."
    return None


def _archive_path(pack_id: str) -> Path:
    root = PACKS_DIR.parent
    if root.name == "static":
        root = root.parent
    elif root.resolve() == Path(tempfile.gettempdir()).resolve():
        root = PACKS_DIR / ".private"
    return root / "backups" / PACKS_DIR.name / f"{pack_id}.zip"


def _release_journal(pack_id: str) -> Path:
    return _archive_path(pack_id).with_name(f".release-{pack_id}.json")


def _ensure_release_finished(pack_id: str) -> None:
    journal = _release_journal(pack_id)
    if journal.exists() or journal.is_symlink():
        raise PackRevisionConflictError("Замена набора не завершена. Перезапустите сервер для восстановления.")


def _build_key(manifest: dict) -> bytes:
    identity = [manifest.get(key) for key in ("id", "version", "buildId")]
    return hashlib.sha256(json.dumps(identity).encode()).digest()


def _previous_version(pack_id: str) -> str:
    installed = read_manifest(PACKS_DIR / pack_id / MANIFEST_NAME)
    if not installed or installed.get("id") != pack_id or not _has_runtime(installed):
        return ""
    try:
        with zipfile.ZipFile(_archive_path(pack_id)) as archive:
            if archive.comment != _build_key(installed):
                return ""
            previous = json.loads(archive.read(MANIFEST_NAME))
            if not isinstance(previous, dict) or previous.get("id") != pack_id or not _has_runtime(previous):
                return ""
            return str(previous.get("version") or "").strip()
    except (OSError, KeyError, ValueError, zipfile.BadZipFile):
        return ""


def previous_pack_version(pack_id: str) -> str:
    """Версия, доступная для возврата с текущей установки."""
    if not is_safe_pack_id(pack_id):
        return ""
    with _pack_lock(packs_dir(), shared=True):
        return _previous_version(pack_id)


def _can_archive(folder: Path, manifest: dict | None) -> bool:
    if not manifest or manifest.get("id") != folder.name or not manifest.get("version") or not _has_runtime(manifest):
        return False
    if not _host_api_supported(manifest.get("hostApiVersion")):
        return False
    entry = folder / str(manifest["entry"]).strip().lstrip("/")
    if not entry.is_file() or entry.stat().st_size == 0:
        return False
    if manifest.get("seed") and load_pack_seed(folder.name) is None:
        return False
    assets = manifest.get("assets", [])
    return isinstance(assets, list) and all(isinstance(asset, str) and (folder / asset).is_file() for asset in assets)


def _pack_files(folder: Path) -> set[str]:
    return {
        path.relative_to(folder).as_posix() for path in folder.rglob("*") if path.is_file() and not path.is_symlink()
    }


def _same_files(source: Path | zipfile.ZipFile, staged: Path) -> bool:
    """Сверяет содержимое поставок с одинаковыми номерами версии и сборки."""
    names = _pack_files(staged)
    if isinstance(source, Path):
        source_names = _pack_files(source)
    else:
        source_names = {info.filename for info in source.infolist() if not info.is_dir()}
    if source_names != names:
        return False
    for name in names:
        original = (source / name).open("rb") if isinstance(source, Path) else source.open(name)
        with original, (staged / name).open("rb") as incoming:
            if hashlib.file_digest(original, "sha256").digest() != hashlib.file_digest(incoming, "sha256").digest():
                return False
    return True


def _write_archive(destination: Path, manifest: dict, pending: Path) -> None:
    """Записывает содержимое текущей установки с привязкой к следующей."""
    with zipfile.ZipFile(pending, "x") as saved:
        saved.comment = _build_key(manifest)
        for name in sorted(_pack_files(destination)):
            saved.write(destination / name, name)


def _stage_backup(
    destination: Path, current: dict | None, staged: Path, manifest: dict, archive: Path, pending: Path
) -> bool:
    """Сохраняет текущую сборку либо переносит привязанную к ней исправную копию."""
    if _can_archive(destination, current):
        archive.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        _write_archive(destination, manifest, pending)
        return True
    if not _previous_version(destination.name):
        return False
    with zipfile.ZipFile(archive) as previous:
        if previous.testzip() is not None or _same_files(previous, staged):
            return False
    shutil.copyfile(archive, pending)
    with zipfile.ZipFile(pending, "a") as saved:
        saved.comment = _build_key(manifest)
    return True


def _switch_installation(destination: Path, staged: Path, manifest: dict) -> None:
    """Меняет установку и одну закрытую копию, даже если они на разных томах."""
    archive = _archive_path(destination.name)
    current = read_manifest(destination / MANIFEST_NAME)
    changed = not current or _build_key(current) != _build_key(manifest) or not _same_files(destination, staged)
    previous = destination.parent / f".previous-{secrets.token_hex(16)}" if destination.exists() else None
    pending = None
    try:
        if changed and current and _has_runtime(manifest):
            pending = archive.with_suffix(f".{secrets.token_hex(16)}.tmp")
            if not _stage_backup(destination, current, staged, manifest, archive, pending):
                pending = None
        if previous is not None:
            destination.rename(previous)
        try:
            staged.rename(destination)
            if pending is not None:
                pending.replace(archive)
            elif changed:
                archive.unlink(missing_ok=True)
        except OSError:
            if destination.exists():
                destination.rename(staged)
            if previous is not None:
                previous.rename(destination)
            raise
        if previous is not None:
            _delete_temporary_pack(previous)
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)


def _candidate_revision(staged: Path, pack_id: str, *, restoring: bool) -> str:
    revision = installed_pack_revision(pack_id)
    if restoring:
        revision += ":" + _file_revision(_archive_path(pack_id))
    return _prepared_revision(staged, revision)


def _prepared_manifest(directory: Path, pack_id: str, token: str, *, verify: bool = True) -> dict | None:
    if not is_safe_pack_id(pack_id) or not isinstance(token, str) or not _PREPARED_TOKEN.fullmatch(token):
        return None
    staged = directory / f".pending-{token}"
    if staged.is_symlink() or not staged.is_dir():
        return None
    manifest = read_manifest(staged / MANIFEST_NAME)
    if not manifest or str(manifest["id"]).strip() != pack_id:
        return None
    if verify and token[32:] != _candidate_revision(staged, pack_id, restoring=token.startswith("1")):
        return None
    return manifest


def _delete_temporary_pack(path: Path) -> bool:
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        return False
    except OSError as error:
        logger.warning("[Site:Packs] Не удалось удалить временный набор: {}", error)
        return False
    return True


def _cleanup_prepared(directory: Path, pack_id: str | None = None) -> None:
    """Убирает просроченные загрузки и кандидатов уже изменённого набора."""
    cutoff = time.time() - PACK_PREPARE_TTL_SEC
    for path in directory.glob(".pending-*"):
        token = path.name.removeprefix(".pending-")
        if not _PREPARED_TOKEN.fullmatch(token) or path.is_symlink() or not path.is_dir():
            continue
        try:
            if path.stat().st_mtime < cutoff or (
                pack_id and _prepared_manifest(directory, pack_id, token, verify=False)
            ):
                _delete_temporary_pack(path)
        except OSError as error:
            logger.warning("[Site:Packs] Не удалось удалить временный набор: {}", error)


def _install_verified(
    directory: Path,
    staged: Path,
    manifest: dict,
    expected_revision: str | None,
    *,
    prepare: bool = False,
    restoring: bool = False,
) -> PackInstallResult:
    """Проверяет владельцев и заменяет сборку под блокировкой каталога."""
    pack_id = str(manifest["id"]).strip()
    version = str(manifest.get("version") or "").strip()
    try:
        _ensure_release_finished(pack_id)
    except PackRevisionConflictError as exc:
        return PackInstallResult(ok=False, pack_id=pack_id, error=str(exc))
    revision = installed_pack_revision(pack_id)
    if expected_revision is not None and revision != expected_revision:
        return PackInstallResult(
            ok=False, pack_id=pack_id, error=f"Набор «{pack_id}» изменился во время загрузки. Обновите список наборов."
        )
    if restoring and (not version or version != _previous_version(pack_id) or not _has_runtime(manifest)):
        return PackInstallResult(ok=False, pack_id=pack_id, error="Предыдущая сборка недоступна.")
    current = read_manifest(directory / pack_id / MANIFEST_NAME)
    replacement = _refuse_replacement(current, manifest, restoring=restoring)
    refusal = replacement[1] if replacement else _type_conflict(pack_id, manifest)
    if refusal:
        logger.warning("[Site:Packs] Набор {} не заменён: {}", pack_id, refusal)
        return PackInstallResult(ok=False, pack_id=pack_id, error=refusal)

    entry = str(manifest.get("entry") or "").strip().lstrip("/")
    if prepare and entry:
        nonce = ("1" if restoring else "0") + secrets.token_hex(16)[1:]
        token = nonce + _candidate_revision(staged, pack_id, restoring=restoring)
        pending = directory / f".pending-{token}"
        staged.rename(pending)
        candidate = dict(manifest, entry=f"/api/web/packs/files/{pending.name}/{entry}")
        candidate.pop("assetBase", None)
        return PackInstallResult(ok=True, pack_id=pack_id, version=version, token=token, manifest=candidate)

    _switch_installation(directory / pack_id, staged, manifest)
    _cleanup_prepared(directory, pack_id)
    logger.info("[Site:Packs] Набор {} версии {} установлен", pack_id, version or "?")
    installed = None
    if entry:
        installed = dict(manifest, entry=f"/api/web/packs/files/{pack_id}/{entry}")
        _set_installation_urls(installed, pack_id)
    return PackInstallResult(ok=True, pack_id=pack_id, version=version, manifest=installed)


def prepared_removed_types(pack_id: str, token: str) -> list[str]:
    """Типы, которые пропадут после применения конкретной сборки."""
    directory = packs_dir()
    with _pack_lock(directory):
        _cleanup_prepared(directory)
        candidate = _prepared_manifest(directory, pack_id, token)
        if candidate is None:
            return []
        current = read_manifest(directory / pack_id / MANIFEST_NAME)
        return sorted(_block_types(current) - _block_types(candidate))


def activate_prepared_pack(pack_id: str, token: str) -> PackInstallResult:
    """Применяет именно ту сборку, которую проверил веб."""
    directory = packs_dir()
    with _pack_lock(directory):
        _cleanup_prepared(directory)
        manifest = _prepared_manifest(directory, pack_id, token)
        if manifest is None:
            return PackInstallResult(
                ok=False, pack_id=pack_id, error="Подготовленная сборка недоступна. Повторите загрузку."
            )
        staged = directory / f".pending-{token}"
        try:
            return _install_verified(
                directory, staged, manifest, expected_revision=None, restoring=token.startswith("1")
            )
        except OSError as error:
            logger.error("[Site:Packs] Не удалось применить сборку {}: {}", pack_id, error)
            return PackInstallResult(ok=False, pack_id=pack_id, error="Не удалось заменить файлы набора.")
        finally:
            if staged.exists():
                _delete_temporary_pack(staged)


def discard_prepared_pack(pack_id: str, token: str) -> bool:
    """Убирает только переданную временную сборку."""
    directory = packs_dir()
    with _pack_lock(directory):
        if _prepared_manifest(directory, pack_id, token, verify=False) is None:
            return False
        return _delete_temporary_pack(directory / f".pending-{token}")


def install_pack_from_zip(
    archive: Path,
    *,
    expected_pack_id: str | None = None,
    prepare: bool = False,
    expected_revision: str | None = None,
    expected_sha256: str | None = None,
) -> PackInstallResult:
    return _install_archive(
        archive, expected_pack_id, expected_revision, prepare=prepare, restoring=False, expected_sha256=expected_sha256
    )


def prepare_previous_pack(pack_id: str) -> PackInstallResult:
    """Готовит локальную предыдущую сборку к обычной проверке вебом."""
    if not is_safe_pack_id(pack_id):
        return PackInstallResult(ok=False, error="Недопустимый id набора")
    with _pack_lock(packs_dir(), shared=True):
        if not _previous_version(pack_id):
            return PackInstallResult(ok=False, pack_id=pack_id, error="Нет предыдущей версии набора.")
        revision = installed_pack_revision(pack_id)
    return _install_archive(_archive_path(pack_id), pack_id, revision, prepare=True, restoring=True)


def _install_archive(
    archive: Path,
    expected_pack_id: str | None,
    expected_revision: str | None,
    *,
    prepare: bool,
    restoring: bool,
    expected_sha256: str | None = None,
) -> PackInstallResult:
    """Применяет проверенные файлы, повторно сверяя владельца под блокировкой."""
    try:
        directory = packs_dir()
        with tempfile.TemporaryDirectory(dir=directory, prefix=".install-") as tmp:
            staged = Path(tmp) / "new"
            report = check_pack_archive(archive, expected_pack_id=expected_pack_id, extract_to=staged)
            if expected_sha256 is not None and (not report["ok"] or report["sha256"] != expected_sha256):
                raise PackRevisionConflictError("Содержимое набора изменилось. Повторите проверку перед установкой.")
            if not report["ok"]:
                return PackInstallResult(ok=False, pack_id=report["pack_id"], error=report["issues"][0]["message"])
            with _pack_lock(directory):
                if prepare:
                    _cleanup_prepared(directory)
                return _install_verified(
                    directory, staged, report["manifest"], expected_revision, prepare=prepare, restoring=restoring
                )
    except PackRevisionConflictError:
        raise
    except Exception as exc:
        logger.error("[Site:Packs] Установка набора из {} не удалась: {}", archive, exc)
        return PackInstallResult(ok=False, error="Не удалось установить файлы набора.")


def _check_download(pack_id: str, payload: bytes) -> dict:
    """Сопоставляет проверенную поставку с установленными наборами без подготовки обновления."""
    with tempfile.TemporaryDirectory() as tmp:
        archive = Path(tmp) / "pack.zip"
        archive.write_bytes(payload)
        report = check_pack_archive(archive, expected_pack_id=pack_id)
    if not report["ok"] or not PACKS_DIR.is_dir():
        return report
    manifest = report["manifest"]
    with _pack_lock(PACKS_DIR, shared=True):
        current = read_manifest(PACKS_DIR / pack_id / MANIFEST_NAME)
        report["removedTypes"] = sorted(_block_types(current) - _block_types(manifest))
        replacement = _refuse_replacement(current, manifest)
        if replacement:
            code, message = replacement
            if code == "settings_conflict":
                message = "Изменение настроек несовместимо с установленной версией. Проверьте миграции."
            elif code == "downgrade":
                message = "Установленная версия новее. Используйте откат для возврата к предыдущей версии."
            report["issues"].append({"code": code, "message": message})
        if _type_conflict(pack_id, manifest):
            report["issues"].append({"code": "type_conflict", "message": "Тип блока занят другим набором."})
    report["ok"] = not report["issues"]
    return report


async def download_and_check_pack(pack_id: str) -> dict | None:
    """Проверяет подписанный архив вне каталога раздачи без установки и запуска бандла."""
    from core.executor import run_io
    from core.rpc import fetch_pack_payload

    if not is_safe_pack_id(pack_id):
        return None
    payload, _ = await fetch_pack_payload(pack_id, timeout=PACK_DOWNLOAD_TIMEOUT_SEC)
    if payload is None:
        return None
    return await run_io(_check_download, pack_id, payload)


async def download_and_install_pack(
    pack_id: str, *, prepare: bool = False, expected_sha256: str | None = None
) -> PackInstallResult:
    """Ставит набор из источника. Архив попадает в каталог паков только после проверки."""
    from core.executor import run_io
    from core.rpc import fetch_pack_payload

    if not is_safe_pack_id(pack_id):
        return PackInstallResult(ok=False, error="недопустимый id пака")

    revision = installed_pack_revision(pack_id)
    payload, error = await fetch_pack_payload(pack_id, timeout=PACK_DOWNLOAD_TIMEOUT_SEC)
    if payload is None:
        if error not in {"доступ к набору не выдан", "набор не найден", "набор не прошёл проверку"}:
            error = "Источник наборов недоступен. Повторите попытку позже."
        logger.warning("[Site:Packs] Набор {} скачать не удалось: {}", pack_id, error)
        return PackInstallResult(ok=False, pack_id=pack_id, error=error)

    def install_payload() -> PackInstallResult:
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / f"{pack_id}.zip"
            archive.write_bytes(payload)
            return install_pack_from_zip(
                archive,
                expected_pack_id=pack_id,
                expected_revision=revision,
                prepare=prepare,
                expected_sha256=expected_sha256,
            )

    return await run_io(install_payload)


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


def remove_pack(pack_id: str, *, expected_revision: str | None = None) -> bool:
    """Удаляет установленный пак вместе с файлами."""
    if not is_safe_pack_id(pack_id):
        return False
    directory = packs_dir()
    destination = directory / pack_id.strip()
    with _pack_lock(directory):
        _ensure_release_finished(pack_id.strip())
        if expected_revision is not None and installed_pack_revision(pack_id) != expected_revision:
            raise PackRevisionConflictError(f"Набор «{pack_id}» изменился. Проверьте использование его блоков ещё раз.")
        if not destination.is_dir():
            return False
        removed = directory / f".removed-{secrets.token_hex(16)}"
        destination.rename(removed)
        try:
            _archive_path(pack_id.strip()).unlink(missing_ok=True)
        except OSError:
            removed.rename(destination)
            raise
        _cleanup_prepared(directory, pack_id.strip())
    _delete_temporary_pack(removed)
    logger.info("[Site:Packs] Набор {} удалён", pack_id)
    return True
