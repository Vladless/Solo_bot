import re
import uuid

from urllib.parse import urlsplit

from sqlalchemy import event, select, text
from sqlalchemy.schema import CreateIndex, CreateSchema, CreateTable

from core.settings.web_config import get_site_url
from database.models.web import WebBlock, WebDomain, WebFlow, WebPage, WebPageVariant, WebPageVariantBlock, WebTheme
from database.models.web_flow_bookmark import WebFlowBookmark
from database.models.web_pack_settings import WebPackOption
from database.site_revision import bump_site_revision
from database.web_default_seed import _apply_captured_site


_SITE_TABLES = (
    WebPage,
    WebTheme,
    WebBlock,
    WebPageVariant,
    WebPageVariantBlock,
    WebFlow,
    WebFlowBookmark,
    WebPackOption,
)
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def normalize_domain(value: str) -> str:
    """Проверяет имя без схемы, порта, пути и масок."""
    try:
        host = value.strip().removesuffix(".").encode("idna").decode("ascii").lower()
    except UnicodeError as exc:
        raise ValueError("Некорректный домен") from exc
    labels = host.split(".")
    if len(host) > 253 or len(labels) < 2 or labels[-1].isdigit() or not all(_LABEL.fullmatch(s) for s in labels):
        raise ValueError("Укажите домен без https://, порта и пути")
    return host


def request_domain(authority: str) -> str | None:
    try:
        return normalize_domain(re.sub(r":[0-9]{1,5}$", "", authority))
    except ValueError:
        return None


def primary_domain() -> str | None:
    return request_domain(urlsplit(get_site_url()).netloc)


async def lock_domain(session, host: str) -> WebDomain | None:
    """Согласует изменения одного домена из обеих админок."""
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": "web_domain:" + host})
    return await session.scalar(
        select(WebDomain).where(WebDomain.host == host).execution_options(populate_existing=True)
    )


async def persist_domain(session, domain: WebDomain, enabled: bool) -> None:
    """Сохраняет домен и обновляет ревизию сайта."""
    domain.enabled = enabled
    session.add(domain)
    await bump_site_revision(session, defer_cache=True)
    await session.flush()


def _select_schema(connection, schema: str, shared: str) -> None:
    """Настраивает только текущую транзакцию, включая повторную после commit."""
    if not re.fullmatch(r"storefront_[0-9a-f]{32}", schema):
        raise ValueError("Некорректная схема сайта")
    connection.execute(
        text("SELECT set_config('search_path', :path, true)"),
        {"path": schema + ", " + connection.dialect.identifier_preparer.quote(shared)},
    )
    if connection.scalar(text("SELECT current_schema()")) != schema:
        raise RuntimeError("Схема сайта недоступна")


async def bind_domain(session, host: str) -> bool:
    """Выбирает оформление. Аккаунты, ключи и расчёты остаются в общей базе."""
    domain = await session.get(WebDomain, host)
    if domain is None:
        return True
    if not domain.enabled:
        return False
    session.info["site_host"] = domain.host
    if not domain.pack_id:
        primary = primary_domain()
        if not primary or primary == host:
            return True
        domain = await session.get(WebDomain, primary)
        if domain is None or not domain.pack_id:
            return True
    schema = domain.designs[domain.pack_id]
    shared = await session.scalar(text("SELECT current_schema()"))
    await (await session.connection()).run_sync(_select_schema, schema, shared)
    session.info["shared_schema"] = shared
    session.info["site_schema"] = schema

    @event.listens_for(session.sync_session, "after_begin")
    def select_again(_, transaction, connection):
        if not transaction.nested:
            _select_schema(connection, schema, shared)

    return True


async def assign_design(session, domain: WebDomain, pack_id: str, seed: dict) -> None:
    """Создаёт оформление один раз и сохраняет правки при смене набора."""
    designs = dict(domain.designs or {})
    if pack_id not in designs:
        schema = "storefront_" + uuid.uuid4().hex
        connection = await session.connection()
        previous = await connection.scalar(text("SHOW search_path"))
        await connection.execute(CreateSchema(schema))
        shared = session.info.get("shared_schema") or await connection.scalar(text("SELECT current_schema()"))
        await connection.run_sync(_select_schema, schema, shared)
        for model in _SITE_TABLES:
            await connection.execute(CreateTable(model.__table__))
            for index in model.__table__.indexes:
                await connection.execute(CreateIndex(index))
        if not await _apply_captured_site(session, seed):
            raise ValueError("В наборе нет оформления")
        await session.flush()
        await connection.execute(text("SELECT set_config('search_path', :path, true)"), {"path": previous})
        designs[pack_id] = schema
    domain.designs = designs
    domain.pack_id = pack_id
    session.add(domain)
    await session.flush()


async def assigned_hosts(session, pack_id: str) -> list[str]:
    return list(await session.scalars(select(WebDomain.host).where(WebDomain.pack_id == pack_id)))
