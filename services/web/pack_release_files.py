import asyncio
import hashlib
import json
import os
import re
import secrets
import tempfile

from collections.abc import Awaitable, Callable
from concurrent.futures import CancelledError
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from threading import Event

from logger import logger

from . import packs
from .pack_archive import MANIFEST_NAME, _block_types, check_pack_archive, pack_contents_sha256
from .packs import PackInstallResult, PackRevisionConflictError


class ReleaseCommitUnknownError(PackRevisionConflictError):
    """Результат фиксации будет проверен при следующем запуске."""


@dataclass(frozen=True)
class ReleaseFiles:
    """Состав установленных наборов до замены и проверенный архив для отката."""

    current: dict
    sha256: str
    binding: str
    previous: dict | None
    can_archive: bool
    other_types: dict[str, set[str]]


def _check_id(pack_id: str) -> None:
    if not packs.is_safe_pack_id(pack_id) or pack_id != pack_id.strip():
        raise PackRevisionConflictError("Некорректный идентификатор набора.")


def _tree_hash(folder: Path) -> str:
    if folder.is_symlink() or any(path.is_symlink() for path in folder.rglob("*")):
        raise PackRevisionConflictError("В установке набора обнаружены символические ссылки.")
    return pack_contents_sha256(folder, packs._pack_files(folder))


def _binding(folder: Path, sha256: str, archive: Path | None) -> str:
    """Различает даже одинаковые файлы после переустановки той же версии."""
    digest = hashlib.sha256(packs._file_revision(folder / MANIFEST_NAME).encode())
    digest.update(bytes.fromhex(sha256))
    if archive is not None and archive.is_file():
        with archive.open("rb") as stream:
            digest.update(hashlib.file_digest(stream, "sha256").digest())
    return digest.hexdigest()


@lru_cache(maxsize=256)
def _catalog_binding(folder: Path, archive: Path, _revision: str) -> str:
    return _binding(folder, _tree_hash(folder), archive)


def release_binding(pack_id: str) -> str:
    """Проверяет доступность пары файлов в каталоге, без извлечения архива."""
    _check_id(pack_id)
    with packs._pack_lock(packs.packs_dir(), shared=True):
        folder = packs.PACKS_DIR / pack_id
        archive = packs._archive_path(pack_id)
        try:
            packs._ensure_release_finished(pack_id)
            if not archive.is_file() or archive.is_symlink() or not packs._previous_version(pack_id):
                return ""
            return _catalog_binding(folder, archive, packs._prepared_revision(folder, packs._file_revision(archive)))
        except (OSError, PackRevisionConflictError):
            return ""


def _previous_report(pack_id: str, current: dict) -> dict:
    archive = packs._archive_path(pack_id)
    if not archive.is_symlink() and packs._previous_version(pack_id):
        report = check_pack_archive(archive, expected_pack_id=pack_id)
        if report["ok"]:
            target = report["manifest"]
            report["removedTypes"] = sorted(_block_types(current) - _block_types(target))
            refusal = packs._refuse_replacement(current, target, restoring=True)
            if refusal:
                report["issues"].append({"code": refusal[0], "message": refusal[1]})
            if packs._type_conflict(pack_id, target):
                report["issues"].append({"code": "type_conflict", "message": "Тип блока занят другим набором."})
            report["ok"] = not report["issues"]
            return report
    raise PackRevisionConflictError("Архив для отката повреждён или недоступен.")


def _inspect(pack_id: str, pending: Path, *, restoring: bool, target: dict | None = None) -> ReleaseFiles:
    """Проверяет реальную возможность вернуть текущую версию через штатный установщик."""
    packs._ensure_release_finished(pack_id)
    folder = packs.PACKS_DIR / pack_id
    archive = packs._archive_path(pack_id)
    current = packs.read_manifest(folder / MANIFEST_NAME) or {}
    previous = _previous_report(pack_id, current) if restoring else None
    others = {
        manifest["id"]: _block_types(manifest) for manifest in packs.list_installed_packs() if manifest["id"] != pack_id
    }
    sha256 = binding = ""
    can_archive = False
    if current and not folder.is_symlink() and not archive.is_symlink():
        try:
            sha256 = _tree_hash(folder)
            binding = _binding(folder, sha256, archive)
            if packs._can_archive(folder, current):
                packs._write_archive(folder, target or current, pending)
                backup = check_pack_archive(pending, expected_pack_id=pack_id)
                can_archive = backup["ok"] and backup["sha256"] == sha256
        except (OSError, ValueError, PackRevisionConflictError):
            logger.warning("[Site:Packs] Не удалось проверить текущие файлы набора {}", pack_id)
    return ReleaseFiles(current, sha256, binding, previous, can_archive, others)


def release_files(pack_id: str, *, restoring: bool = False) -> ReleaseFiles:
    """Проверяет последствия замены без изменения установки и её архива."""
    _check_id(pack_id)
    with packs._pack_lock(packs.packs_dir(), shared=True), tempfile.TemporaryDirectory() as tmp:
        return _inspect(pack_id, Path(tmp) / "backup.zip", restoring=restoring)


@dataclass(frozen=True)
class _Swap:
    """Журнал обратимого переключения между каталогами на отдельных томах."""

    pack_id: str
    nonce: str
    had_archive: bool

    @property
    def destination(self) -> Path:
        return packs.PACKS_DIR / self.pack_id

    @property
    def previous(self) -> Path:
        return packs.PACKS_DIR / f".previous-{self.pack_id}-{self.nonce}"

    @property
    def archive(self) -> Path:
        return packs._archive_path(self.pack_id)

    @property
    def pending(self) -> Path:
        return self.archive.with_suffix(f".{self.nonce}.tmp")

    @property
    def saved(self) -> Path:
        return self.archive.with_suffix(f".{self.nonce}.old")

    def record(self, before: str, binding: str) -> None:
        journal = packs._release_journal(self.pack_id)
        temp = journal.with_suffix(f".{self.nonce}.tmp")
        payload = {
            "packId": self.pack_id,
            "nonce": self.nonce,
            "hadArchive": self.had_archive,
            "before": before,
            "binding": binding,
        }
        payload["checksum"] = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        try:
            with temp.open("x", encoding="utf-8") as stream:
                json.dump(payload, stream)
                stream.flush()
                os.fsync(stream.fileno())
            temp.rename(journal)
        finally:
            temp.unlink(missing_ok=True)

    def switch(self, staged: Path) -> None:
        self.destination.rename(self.previous)
        staged.rename(self.destination)
        if self.had_archive:
            self.archive.rename(self.saved)
        self.pending.rename(self.archive)

    def finish(self, *, committed: bool) -> None:
        """Завершает или отменяет любой уже выполненный шаг переключения."""
        abandoned = packs.PACKS_DIR / f".removed-{self.pack_id}-{self.nonce}"
        if not committed:
            if self.saved.exists():
                self.saved.replace(self.archive)
            elif not self.had_archive:
                self.archive.unlink(missing_ok=True)
            if self.previous.exists():
                if self.destination.exists():
                    self.destination.rename(abandoned)
                self.previous.rename(self.destination)
        else:
            self.saved.unlink(missing_ok=True)
            packs._delete_temporary_pack(self.previous)
        packs._delete_temporary_pack(abandoned)
        self.pending.unlink(missing_ok=True)
        packs._release_journal(self.pack_id).unlink(missing_ok=True)

    def recover(self, expected: str, *, committed: bool) -> None:
        """Перед продолжением сверяет фактическую пару с записью в журнале."""
        folder = self.destination if committed or not self.previous.exists() else self.previous
        archive = self.archive if committed or not self.saved.exists() else self.saved
        if not committed and not self.had_archive:
            archive = None
        if (
            folder.is_symlink()
            or (archive is not None and archive.is_symlink())
            or (packs.read_manifest(folder / MANIFEST_NAME) or {}).get("id") != self.pack_id
            or _binding(folder, _tree_hash(folder), archive) != expected
        ):
            raise PackRevisionConflictError("Файлы установки не соответствуют журналу.")
        self.finish(committed=committed)


def _check_candidate(pack_id: str, token: str, *, restoring: bool) -> dict:
    directory = packs.PACKS_DIR
    packs._cleanup_prepared(directory)
    manifest = packs._prepared_manifest(directory, pack_id, token)
    if not manifest or token.startswith("1") != restoring:
        raise PackRevisionConflictError("Подготовленная сборка недоступна. Повторите загрузку.")
    current = packs.read_manifest(directory / pack_id / MANIFEST_NAME)
    replacement = packs._refuse_replacement(current, manifest, restoring=restoring)
    refusal = replacement[1] if replacement else packs._type_conflict(pack_id, manifest)
    if refusal:
        raise PackRevisionConflictError(refusal)
    return manifest


type _Validate = Callable[[ReleaseFiles, dict, str], None]
type _Commit = Callable[[ReleaseFiles, dict, str, str], Awaitable[None]]


def _activate(
    pack_id: str,
    token: str,
    restoring: bool,
    validate: _Validate | None,
    commit: _Commit,
    loop: asyncio.AbstractEventLoop,
    cancelled: Event,
) -> PackInstallResult:
    _check_id(pack_id)
    with packs._pack_lock(packs.packs_dir()):
        manifest = _check_candidate(pack_id, token, restoring=restoring)
        staged = packs.PACKS_DIR / f".pending-{token}"
        swap = _Swap(pack_id, secrets.token_hex(16), packs._archive_path(pack_id).exists())
        swap.archive.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        try:
            files = _inspect(pack_id, swap.pending, restoring=restoring, target=manifest)
            sha256 = _tree_hash(staged)
            if not files.can_archive or not packs._has_runtime(manifest) or sha256 == files.sha256:
                raise PackRevisionConflictError("Невозможно сохранить совместную точку возврата.")
            if restoring and (not files.previous or not files.previous["ok"] or files.previous["sha256"] != sha256):
                raise PackRevisionConflictError("Архив для отката изменился. Повторите проверку.")
            if validate:
                validate(files, manifest, sha256)
            binding = _binding(staged, sha256, swap.pending)
            if cancelled.is_set():
                raise asyncio.CancelledError
            swap.record(files.binding, binding)
            try:
                swap.switch(staged)
                entry = str(manifest["entry"]).strip().lstrip("/")
                installed = dict(manifest, entry=f"/api/web/packs/files/{pack_id}/{entry}")
                packs._set_installation_urls(installed, pack_id)
                asyncio.run_coroutine_threadsafe(commit(files, manifest, sha256, binding), loop).result()
            except CancelledError as exc:
                raise ReleaseCommitUnknownError("Запись версии прервана. Нужна сверка при запуске.") from exc
            except ReleaseCommitUnknownError:
                raise
            except BaseException:
                swap.finish(committed=False)
                raise
            try:
                swap.finish(committed=True)
                packs._cleanup_prepared(packs.PACKS_DIR, pack_id)
            except OSError as error:
                logger.warning("[Site:Packs] Не удалось очистить журнал замены {}: {}", pack_id, error)
            return PackInstallResult(
                ok=True, pack_id=pack_id, manifest=installed, version=str(manifest.get("version") or "").strip()
            )
        finally:
            swap.pending.unlink(missing_ok=True)


async def activate_pack_release(
    pack_id: str,
    token: str,
    *,
    restoring: bool,
    commit: _Commit,
    validate: _Validate | None = None,
) -> PackInstallResult:
    """Держит блокировку в отдельном потоке до исхода транзакции БД."""
    cancelled = Event()
    loop = asyncio.get_running_loop()
    worker = asyncio.create_task(
        asyncio.to_thread(_activate, pack_id, token, restoring, validate, commit, loop, cancelled)
    )
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        cancelled.set()
        while not worker.done():
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                continue
        raise
    except OSError as error:
        raise PackRevisionConflictError("Не удалось заменить файлы набора.") from error


def _recover_pack(path: Path, loop: asyncio.AbstractEventLoop, read_binding: Callable[[str], Awaitable[str]]) -> None:
    pack_id = path.stem.removeprefix(".release-")
    _check_id(pack_id)
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 4096:
        raise PackRevisionConflictError("Недопустимый файл журнала.")
    data = json.loads(path.read_text(encoding="utf-8"))
    checksum = data.pop("checksum")
    if (
        hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest() != checksum
        or data["packId"] != pack_id
        or not re.fullmatch(r"[a-f0-9]{32}", data["nonce"])
        or not re.fullmatch(r"[a-f0-9]{64}", data["binding"])
        or not re.fullmatch(r"[a-f0-9]{64}", data["before"])
        or type(data["hadArchive"]) is not bool
    ):
        raise PackRevisionConflictError("Повреждён журнал замены набора.")
    swap = _Swap(pack_id, data["nonce"], data["hadArchive"])
    marker = asyncio.run_coroutine_threadsafe(read_binding(pack_id), loop).result()
    committed = marker == data["binding"]
    swap.recover(data["binding"] if committed else data["before"], committed=committed)


def _recover(loop: asyncio.AbstractEventLoop, read_binding: Callable[[str], Awaitable[str]]) -> None:
    if not packs.PACKS_DIR.is_dir():
        return
    with packs._pack_lock(packs.PACKS_DIR):
        root = packs._archive_path("default").parent
        for path in root.glob(".release-*.json"):
            try:
                _recover_pack(path, loop, read_binding)
            except Exception as error:
                logger.error(
                    "[Site:Packs] Ошибка восстановления {} ({}), замена набора заблокирована",
                    path.name,
                    type(error).__name__,
                )
                continue
            logger.info("[Site:Packs] Восстановление по журналу {} завершено", path.name)


async def recover_pack_releases(read_binding: Callable[[str], Awaitable[str]]) -> None:
    """Сверяет незавершённые замены с маркерами в БД при старте."""
    await asyncio.to_thread(_recover, asyncio.get_running_loop(), read_binding)
