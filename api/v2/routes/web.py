import hashlib
import hmac
import re
import uuid

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.depends import (
    _identity_from_cookie,
    get_session,
    verify_identity_admin,
    verify_identity_designer,
    verify_identity_token,
)
from api.module_routers import available_extension_refs
from api.shared.pack_assets import router as pack_assets_router
from api.v2.routes._data_uri_migration import migrate_json_data_uris, track_restore_uploads
from api.v2.routes.flows import restore_flows
from api.v2.schemas import WebBlockResponse, WebPageResponse, WebPageUpdate, WebTheme
from api.v2.schemas.flows import FlowCreate
from api.v2.schemas.marketing import SETTING_KEY, MarketingSettings
from api.v2.schemas.web import (
    WebPageSaveResponse,
    WebPageThemeResponse,
    WebPageThemeUpdate,
    WebPageVariantCreate,
    WebPageVariantCreated,
    WebPageVariantSummary,
    WebPageVariantUpdate,
    WebPageVariantsResponse,
    WebUploadResponse,
)
from core.client_origin import WEB_ORIGINS, normalize_campaign
from core.constants import PAYMENT_SYSTEMS_EXCLUDED
from core.executor import run_io
from database.models import (
    AuditEvent,
    Key,
    User,
    WebBlock,
    WebCustomElementBuild,
    WebErrorReport,
    WebFlow,
    WebFlowEvent,
    WebPage,
    WebPageVariant,
    WebPageVariantBlock,
    WebPageView,
    WebTheme as WebThemeModel,
)
from database.site_revision import bump_site_revision
from database.web_layout import KNOWN_PAGE_SLUGS, find_block_locations
from database.web_pack_settings import assign_block_ids, copied_variant_overrides, retained_variant_overrides
from logger import logger


UPLOAD_DIR = Path("static/web_uploads")
ALLOWED_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico", ".mp4", ".webm"})
MAX_FILE_SIZE = 100 * 1024 * 1024
_IMAGE_RESIZE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".webp"})

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9\-]*$")

EXTENSION_CONTENT_TYPES: dict[str, frozenset[str]] = {
    ".ico": frozenset({"image/x-icon", "image/vnd.microsoft.icon", "application/octet-stream"}),
    ".png": frozenset({"image/png"}),
    ".jpg": frozenset({"image/jpeg"}),
    ".jpeg": frozenset({"image/jpeg"}),
    ".gif": frozenset({"image/gif"}),
    ".webp": frozenset({"image/webp"}),
    ".svg": frozenset({"image/svg+xml", "text/xml", "application/xml", "text/plain"}),
    ".mp4": frozenset({"video/mp4"}),
    ".webm": frozenset({"video/webm"}),
}


_SVG_NS = "http://www.w3.org/2000/svg"
_XLINK_NS = "http://www.w3.org/1999/xlink"
_SVG_ALLOWED_TAGS = frozenset({
    "svg",
    "g",
    "path",
    "rect",
    "circle",
    "ellipse",
    "line",
    "polyline",
    "polygon",
    "text",
    "tspan",
    "textpath",
    "defs",
    "lineargradient",
    "radialgradient",
    "stop",
    "clippath",
    "mask",
    "pattern",
    "use",
    "symbol",
    "title",
    "desc",
    "marker",
    "metadata",
    "filter",
    "fegaussianblur",
    "feoffset",
    "feblend",
    "femerge",
    "femergenode",
    "fecolormatrix",
    "fecomposite",
    "feflood",
    "femorphology",
    "fedropshadow",
    "fespecularlighting",
    "fediffuselighting",
    "fepointlight",
    "fedistantlight",
    "fetile",
    "feturbulence",
    "fedisplacementmap",
    "fecomponenttransfer",
    "fefuncr",
    "fefuncg",
    "fefuncb",
    "fefunca",
    "switch",
})
_SVG_BAD_URL_SCHEMES = ("javascript:", "vbscript:", "data:text/html")


def _svg_local(name: str) -> str:
    return str(name).rsplit("}", 1)[-1].lower()


def _scrub_svg_element(elem) -> None:
    for attr in list(elem.attrib.keys()):
        local = _svg_local(attr)
        value = elem.attrib.get(attr) or ""
        if local.startswith("on"):
            del elem.attrib[attr]
            continue
        if local == "href":
            clean = re.sub(r"\s", "", value).lower()
            if any(clean.startswith(scheme.replace(" ", "")) for scheme in _SVG_BAD_URL_SCHEMES):
                del elem.attrib[attr]
                continue
        if local == "style":
            low = value.lower()
            if "javascript:" in low or "expression(" in low or "@import" in low or "behavior:" in low:
                del elem.attrib[attr]
    for child in list(elem):
        if _svg_local(child.tag) not in _SVG_ALLOWED_TAGS:
            elem.remove(child)
        else:
            _scrub_svg_element(child)


def _sanitize_svg(data: bytes) -> bytes:
    """Очищает SVG и отклоняет файл, если безопасный разбор не удался."""
    from xml.etree.ElementTree import register_namespace

    from defusedxml.ElementTree import ParseError, fromstring, tostring
    from defusedxml.common import DefusedXmlException

    register_namespace("", _SVG_NS)
    register_namespace("xlink", _XLINK_NS)
    try:
        root = fromstring(data)
        if _svg_local(root.tag) != "svg":
            raise ValueError("Ожидался корневой элемент SVG")
        _scrub_svg_element(root)
        return tostring(root, encoding="utf-8")
    except (DefusedXmlException, ParseError, ValueError, LookupError, RecursionError) as exc:
        raise HTTPException(400, "Некорректный SVG-файл") from exc


router = APIRouter(tags=["Web"])
router.include_router(pack_assets_router)


_ADMIN_ACTION_PHRASES = {
    "page.create": "создал страницу",
    "page.update": "сохранил страницу",
    "page.delete": "удалил страницу",
    "page.theme.update": "сохранил тему страницы",
    "page.theme.patch": "изменил настройки темы страницы",
    "page.title.update": "переименовал страницу",
    "variant.create": "создал вариант страницы",
    "variant.update": "сохранил вариант страницы",
    "variant.delete": "удалил вариант страницы",
    "design.install_default": "поставил оформление по умолчанию",
    "design.install_pack": "поставил оформление набора",
    "design.create_pack": "создал свой набор",
    "design.delete_pack": "удалил набор",
    "design.capture_pack": "снял слепок оформления набора",
    "design.import_pack_file": "импортировал набор файлом",
    "design.import_pack_zip": "импортировал набор архивом",
    "design.pack_settings": "изменил настройки набора",
    "design.rollback": "откатил оформление",
    "design.backup": "создал резервную копию сайта",
    "design.restore": "восстановил сайт из резервной копии",
    "pack.update": "обновил набор и сохранил точку возврата",
    "pack.restore": "восстановил код, настройки и оформление набора",
    "design.showcase": "переключил режим витрины",
    "blocks.import_pack": "импортировал блоки набора",
    "notify.rules.update": "изменил правила уведомлений",
    "analytics.reset": "сбросил аналитику сайта",
    "pwa_icon.set": "сменил иконку приложения",
}


def _custom_element_blueprint_changes(before, after) -> list[dict]:
    def safe_value(value, limit: int) -> str:
        return re.sub(r"[^a-zA-Z0-9._-]", "_", str(value or "").strip())[:limit]

    def index(items) -> dict[str, dict]:
        if not isinstance(items, list):
            return {}
        result = {}
        for item in items:
            if not isinstance(item, dict):
                continue
            slug = item.get("slug")
            if not isinstance(slug, str) or not slug.strip():
                continue
            blueprint_id = item.get("id")
            key = str(blueprint_id or slug).strip()[:128]
            if key:
                result[key] = item
        return result

    old_by_id = index(before)
    new_by_id = index(after)
    changes: list[dict] = []
    for key in sorted(old_by_id.keys() | new_by_id.keys()):
        old = old_by_id.get(key)
        new = new_by_id.get(key)
        if old == new:
            continue
        item = new or old or {}
        slug = item.get("slug")
        runtime = item.get("runtime")
        fields = sorted(
            safe_value(field, 64)
            for field in (old or {}).keys() | (new or {}).keys()
            if (old or {}).get(field) != (new or {}).get(field)
        )[:50]
        changes.append({
            "operation": "created" if old is None else "deleted" if new is None else "updated",
            "slug": safe_value(slug, 64),
            "runtime": safe_value(runtime, 40),
            "fields": fields,
        })
    return changes[:100]


def _safe_custom_element_log_value(value, limit: int) -> str:
    return re.sub(r"[^a-zA-Z0-9._-]", "_", str(value or "").strip())[:limit]


def _custom_element_wiring_summary(value) -> dict:
    wiring = value if isinstance(value, dict) else {}
    chrome = wiring.get("chrome") if isinstance(wiring.get("chrome"), dict) else {}
    screens = wiring.get("screens") if isinstance(wiring.get("screens"), list) else []
    return {
        "screens": len(screens),
        "header": _safe_custom_element_log_value(chrome.get("header"), 64),
        "footer": _safe_custom_element_log_value(chrome.get("footer"), 64),
    }


def _custom_element_block_configs(blocks) -> dict[tuple[str, str], list[tuple[int, dict]]]:
    configs: dict[tuple[str, str], list[tuple[int, dict]]] = {}
    for block in blocks:
        block_type = block.get("type") if isinstance(block, dict) else getattr(block, "type", None)
        data = block.get("data") if isinstance(block, dict) else getattr(block, "data", None)
        if block_type != "customElement" or not isinstance(data, dict):
            continue
        slug = data.get("customElementSlug")
        blueprint_id = data.get("customElementBlueprintId")
        runtime = data.get("customElementRuntime")
        identity = str(slug or blueprint_id or "").strip()[:128]
        if not identity:
            continue
        key = (_safe_custom_element_log_value(identity, 64), _safe_custom_element_log_value(runtime, 40))
        order = block.get("order", 0) if isinstance(block, dict) else getattr(block, "order", 0)
        try:
            sort_order = int(order)
        except (TypeError, ValueError):
            sort_order = 0
        configs.setdefault(key, []).append((sort_order, data))
    return configs


async def _audit_web_admin(
    session: AsyncSession,
    identity,
    action: str,
    *,
    entity_type: str | None = None,
    entity_id: str | int | None = None,
    metadata: dict | None = None,
) -> None:
    """Пишет действие админа над сайтом в журнал аудита (event_type=web_admin_action) и в лог."""
    target = f" «{entity_id}»" if entity_id not in (None, "") else ""
    phrase = _ADMIN_ACTION_PHRASES.get(action)
    who = getattr(identity, "email", None) or getattr(identity, "id", None) or "админ"
    if phrase:
        logger.info("[Site:Admin] {} {}{}", who, phrase, target)
    else:
        logger.debug("[Site:Admin] {} выполнил действие {}{}", who, action, target)
    try:
        from audit import safe_record_audit_event

        await safe_record_audit_event(
            session,
            event_type="web_admin_action",
            channel="api",
            path_or_handler=action,
            actor_identity_id=getattr(identity, "id", None),
            actor_tg_id=getattr(identity, "tg_id", None),
            entity_type=entity_type,
            entity_id=entity_id,
            metadata=metadata,
        )
    except Exception as exc:
        logger.debug("[Site] Не удалось записать действие в журнал ({})", type(exc).__name__)


class BlockLocationItem(BaseModel):
    type: str
    slug: str
    tab_group: str | None = None
    tab_id: str | None = None
    screen_group: str | None = None
    screen_id: str | None = None
    pack_screen: str | None = None
    presentation: str | None = None


class BlockLocationsResponse(BaseModel):
    locations: list[BlockLocationItem]


class WebPagesListResponse(BaseModel):
    slugs: list[str]


class WebPageCreateBody(BaseModel):
    slug: str
    title: str | None = None


CORE_PAGE_SLUGS = frozenset({
    "landing",
    "dashboard",
    "login",
    "checkout",
    "tariffs",
})


DEFAULT_VARIANT_KEY = "default"
DEFAULT_VARIANT_NAME = "Основной"


def _normalize_variant_key(value: str | None) -> str:
    raw = (value or "").strip().lower()
    normalized = re.sub(r"[^a-z0-9]+", "-", raw).strip("-")
    if not normalized:
        return DEFAULT_VARIANT_KEY
    return normalized[:64].strip("-") or DEFAULT_VARIANT_KEY


def _normalize_variant_name(value: str | None, fallback: str) -> str:
    name = (value or "").strip()
    return name[:255] if name else fallback


def _variant_summary(row: WebPageVariant) -> WebPageVariantSummary:
    return WebPageVariantSummary(
        key=row.variant_key,
        name=row.name or row.variant_key,
        is_active=bool(row.is_active),
    )


@router.get(
    "/api/web/pages",
    response_model=WebPagesListResponse,
    description=(
        "Список slug всех страниц сайта (для экспорта/импорта). "
        "Включает известные страницы, даже если запись ещё не создана."
    ),
)
async def list_web_pages(
    session: AsyncSession = Depends(get_session),
):
    """Возвращает slug страниц для обмена, включая известные страницы без записи в базе."""
    result = await session.execute(select(WebPage.slug).order_by(WebPage.slug))
    from_db = {row[0] for row in result.fetchall()}
    slugs = sorted(from_db | set(KNOWN_PAGE_SLUGS))
    return WebPagesListResponse(slugs=slugs)


@router.get("/api/web/block-locations", response_model=BlockLocationsResponse, response_model_exclude_unset=True)
async def get_block_locations(
    request: Request,
    types: str | None = Query(None, max_length=8192),
    session: AsyncSession = Depends(get_session),
    intent: str | None = None,
    ab: str | None = None,
    screens: bool = False,
):
    """Находит опубликованный адрес по назначению или типам блоков."""
    from core.redis_cache import cache_get, cache_key, cache_set
    from database.site_revision import get_site_revision
    from database.web_layout import find_navigation_locations, is_navigation_intent

    if (types is None) == (intent is None):
        raise HTTPException(422, "Передайте либо назначение, либо типы блоков")
    bucket = (ab or "").strip().lower()
    if bucket and not re.fullmatch("[a-z]", bucket):
        raise HTTPException(422, "Некорректный вариант страницы")
    ckey = None
    if intent is not None:
        if not is_navigation_intent(intent):
            raise HTTPException(422, "Некорректное назначение")
        if screens:
            operations = await available_extension_refs(request.app)
            locations = await find_navigation_locations(session, intent, ab_bucket=bucket, screen_operations=operations)
        else:
            locations = await find_navigation_locations(session, intent, ab_bucket=bucket)
        locations = locations[:1]
    else:
        wanted = list(dict.fromkeys(item.strip() for item in (types or "").split(",") if item.strip()))
        if not wanted:
            return BlockLocationsResponse(locations=[])
        rev = await get_site_revision(session)
        digest = hashlib.sha256(",".join(wanted).encode()).hexdigest()
        ckey = cache_key("web_block_locations_v2", session.info.get("site_schema", "primary"), digest, bucket, rev)
        cached = await cache_get(ckey)
        if isinstance(cached, dict):
            return BlockLocationsResponse.model_validate(cached)
        locations = await find_block_locations(session, wanted, ab_bucket=bucket)

    response = BlockLocationsResponse(
        locations=[
            BlockLocationItem(
                type=item.type,
                slug=item.slug,
                tab_group=item.tab_group,
                tab_id=item.tab_id,
                screen_group=item.screen_group,
                screen_id=item.screen_id,
                **({"pack_screen": item.pack_screen} if item.pack_screen else {}),
                **({"presentation": item.presentation} if item.presentation else {}),
            )
            for item in locations
        ]
    )
    if ckey:
        await cache_set(ckey, response.model_dump(mode="json", exclude_unset=True), 300)
    return response


@router.post("/api/web/pages", response_model=WebPagesListResponse)
async def create_web_page(
    body: WebPageCreateBody,
    session: AsyncSession = Depends(get_session),
    identity=Depends(verify_identity_designer),
):
    slug = (body.slug or "").strip().lower()
    if not _SLUG_RE.match(slug) or len(slug) > 64:
        raise HTTPException(status_code=400, detail="invalid_slug")
    existing = await session.execute(select(WebPage).where(WebPage.slug == slug))
    if existing.scalar_one_or_none() is not None:
        raise HTTPException(status_code=409, detail="slug_already_exists")
    title = (body.title or slug).strip()[:255] or slug
    page = WebPage(slug=slug, title=title)
    session.add(page)
    await session.flush()
    variant = WebPageVariant(
        page_slug=slug,
        variant_key=DEFAULT_VARIANT_KEY,
        name=DEFAULT_VARIANT_NAME,
        is_active=True,
        theme_tokens={},
    )
    session.add(variant)
    await session.flush()
    await bump_site_revision(session)
    await _audit_web_admin(session, identity, "page.create", entity_type="page", entity_id=slug)
    result = await session.execute(select(WebPage.slug).order_by(WebPage.slug))
    from_db = {row[0] for row in result.fetchall()}
    slugs = sorted(from_db | set(KNOWN_PAGE_SLUGS))
    return WebPagesListResponse(slugs=slugs)


@router.delete("/api/web/pages/{slug}", response_model=WebPagesListResponse)
async def delete_web_page(
    slug: str,
    session: AsyncSession = Depends(get_session),
    identity=Depends(verify_identity_designer),
):
    if slug in CORE_PAGE_SLUGS:
        raise HTTPException(status_code=403, detail="core_page_protected")
    page_q = await session.execute(select(WebPage).where(WebPage.slug == slug))
    page = page_q.scalar_one_or_none()
    if page is None:
        raise HTTPException(status_code=404, detail="page_not_found")
    variants_q = await session.execute(select(WebPageVariant.id).where(WebPageVariant.page_slug == slug))
    variant_ids = [row[0] for row in variants_q.fetchall()]
    if variant_ids:
        await session.execute(delete(WebPageVariantBlock).where(WebPageVariantBlock.variant_id.in_(variant_ids)))
        await session.execute(delete(WebPageVariant).where(WebPageVariant.page_slug == slug))
    await session.execute(delete(WebBlock).where(WebBlock.page_slug == slug))
    await session.execute(delete(WebThemeModel).where(WebThemeModel.page_slug == slug))
    await session.delete(page)

    flows_q = await session.execute(select(WebFlow))
    for flow in flows_q.scalars().all():
        nodes = flow.nodes
        if not isinstance(nodes, list):
            continue
        changed = False
        new_nodes = []
        for node in nodes:
            if (
                isinstance(node, dict)
                and node.get("type") != "pack"
                and (node.get("page_slug") == slug or node.get("pageSlug") == slug)
            ):
                node = dict(node)
                if node.get("page_slug") == slug:
                    node["page_slug"] = None
                if node.get("pageSlug") == slug:
                    node["pageSlug"] = None
                changed = True
            new_nodes.append(node)
        if changed:
            flow.nodes = new_nodes

    await session.flush()
    await bump_site_revision(session)
    await _audit_web_admin(session, identity, "page.delete", entity_type="page", entity_id=slug)
    result = await session.execute(select(WebPage.slug).order_by(WebPage.slug))
    from_db = {row[0] for row in result.fetchall()}
    slugs = sorted(from_db | set(KNOWN_PAGE_SLUGS))
    return WebPagesListResponse(slugs=slugs)


async def get_or_create_page(session: AsyncSession, slug: str) -> WebPage:
    result = await session.execute(select(WebPage).where(WebPage.slug == slug))
    page = result.scalar_one_or_none()
    if page is None:
        if slug not in KNOWN_PAGE_SLUGS:
            raise HTTPException(status_code=404, detail="page_not_found")
        page = WebPage(slug=slug, title=slug)
        session.add(page)
        await session.flush()
    return page


async def _list_variants(session: AsyncSession, slug: str) -> list[WebPageVariant]:
    result = await session.execute(
        select(WebPageVariant)
        .where(WebPageVariant.page_slug == slug)
        .order_by(WebPageVariant.is_active.desc(), WebPageVariant.created_at, WebPageVariant.variant_key)
    )
    return list(result.scalars().all())


async def _get_theme_tokens_for_legacy_page(session: AsyncSession, slug: str) -> dict:
    theme_result = await session.execute(select(WebThemeModel).where(WebThemeModel.page_slug == slug))
    theme_row = theme_result.scalar_one_or_none()
    return dict(theme_row.tokens or {}) if theme_row else {}


async def _get_legacy_blocks(session: AsyncSession, slug: str) -> list[WebBlock]:
    blocks_result = await session.execute(
        select(WebBlock).where(WebBlock.page_slug == slug).order_by(WebBlock.order, WebBlock.id)
    )
    return list(blocks_result.scalars().all())


async def _ensure_page_variants(session: AsyncSession, slug: str) -> list[WebPageVariant]:
    await get_or_create_page(session, slug)
    variants = await _list_variants(session, slug)
    if variants:
        if not any(variant.is_active for variant in variants):
            variants[0].is_active = True
            await session.flush()
            variants = await _list_variants(session, slug)
        return variants

    legacy_blocks = await _get_legacy_blocks(session, slug)
    theme_tokens = await _get_theme_tokens_for_legacy_page(session, slug)
    variant = WebPageVariant(
        page_slug=slug,
        variant_key=DEFAULT_VARIANT_KEY,
        name=DEFAULT_VARIANT_NAME,
        is_active=True,
        theme_tokens=theme_tokens,
    )
    session.add(variant)
    await session.flush()
    for legacy_block in legacy_blocks:
        session.add(
            WebPageVariantBlock(
                variant_id=variant.id,
                order=legacy_block.order,
                type=legacy_block.type,
                data=legacy_block.data,
            )
        )
    await session.flush()
    return await _list_variants(session, slug)


async def _resolve_variant(
    session: AsyncSession,
    slug: str,
    variant_key: str | None,
    ab_bucket: str | None = None,
) -> tuple[WebPageVariant, list[WebPageVariant]]:
    variants = await _ensure_page_variants(session, slug)
    desired_key = _normalize_variant_key(variant_key) if variant_key else ""
    if desired_key:
        current = next((variant for variant in variants if variant.variant_key == desired_key), None)
        if current is None:
            raise HTTPException(404, "Вариант страницы не найден")
        return current, variants
    active = next((variant for variant in variants if variant.is_active), variants[0])
    active_variants = [variant for variant in variants if variant.is_active]
    bucket = (ab_bucket or "").strip().lower()
    if bucket and len(bucket) == 1 and bucket.isalpha() and len(active_variants) > 1:
        idx = ord(bucket) - ord("a")
        return active_variants[idx % len(active_variants)], variants
    return active, variants


async def _get_variant_blocks(session: AsyncSession, variant_id: str) -> list[WebBlockResponse]:
    blocks_result = await session.execute(
        select(WebPageVariantBlock)
        .where(WebPageVariantBlock.variant_id == variant_id)
        .order_by(WebPageVariantBlock.order, WebPageVariantBlock.id)
    )
    return [WebBlockResponse.model_validate(block) for block in blocks_result.scalars().all()]


async def _build_page_response(
    session: AsyncSession,
    slug: str,
    current: WebPageVariant,
    variants: list[WebPageVariant] | None = None,
) -> WebPageResponse:
    current_variants = variants or await _list_variants(session, slug)
    active = next((variant for variant in current_variants if variant.is_active), current)
    blocks = await _get_variant_blocks(session, current.id)
    theme = WebTheme(tokens=dict(current.theme_tokens or {}))
    return WebPageResponse(
        slug=slug,
        blocks=blocks,
        theme=theme,
        variant_key=current.variant_key,
        active_variant_key=active.variant_key,
        variants=[_variant_summary(variant) for variant in current_variants],
    )


async def _set_active_variant(session: AsyncSession, slug: str, variant_key: str) -> list[WebPageVariant]:
    variants = await _list_variants(session, slug)
    matched = False
    for variant in variants:
        is_target = variant.variant_key == variant_key
        variant.is_active = is_target
        matched = matched or is_target
    if not matched:
        raise HTTPException(404, "Вариант страницы не найден")
    await session.flush()
    return await _list_variants(session, slug)


def _generate_variant_key(existing_keys: set[str], requested_key: str | None, requested_name: str | None) -> str:
    base = _normalize_variant_key(requested_key or requested_name)
    if not base:
        base = DEFAULT_VARIANT_KEY
    if base not in existing_keys:
        return base
    suffix = 2
    while True:
        candidate = f"{base}-{suffix}"
        if candidate not in existing_keys:
            return candidate[:64]
        suffix += 1


async def _standalone_tariffs(session: AsyncSession, page: WebPageResponse) -> WebPageResponse:
    """Подставляет родные блоки старого дизайна Halo без изменения сохранённой страницы."""
    if page.slug != "tariffs" or [b.type for b in page.blocks] != ["title", "defaultTariffsGrid", "defaultCtaBanner"]:
        return page
    title, grid, banner = page.blocks
    if (
        title.data.get("anchor") != "tariffs"
        or grid.data.get("ctaFlowId") != "guest-purchase"
        or banner.data.get("ctaFlowId") != "trial"
    ):
        return page
    from services.web.packs import installed_pack_block_types

    installed = await run_io(installed_pack_block_types)
    native = {"haloTariffBuilder", "haloTrialCta"}
    if not native.issubset(installed.get("halo", {}).get("types", [])):
        return page
    if any({grid.type, banner.type}.intersection(pack["types"]) for pack in installed.values()):
        return page
    landing = await session.scalars(
        select(WebPageVariantBlock.type)
        .join(WebPageVariant, WebPageVariant.id == WebPageVariantBlock.variant_id)
        .where(
            WebPageVariant.page_slug == "landing",
            WebPageVariant.is_active.is_(True),
            WebPageVariantBlock.type.in_(native),
        )
    )
    if not native.issubset(landing):
        return page
    trial_data = dict(banner.data)
    if trial_data.get("ctaLabel"):
        trial_data.setdefault("submitLabel", trial_data["ctaLabel"])
    blocks = [
        title,
        grid.model_copy(update={"type": "haloTariffBuilder"}),
        banner.model_copy(update={"type": "haloTrialCta", "data": trial_data}),
    ]
    return page.model_copy(update={"blocks": blocks})


@router.get("/api/web/pages/{slug}", response_model=WebPageResponse)
async def get_web_page(
    slug: str,
    variant: str | None = Query(default=None),
    ab: str | None = Query(default=None),
    session: AsyncSession = Depends(get_session),
):
    if not slug or len(slug) > 64 or not _SLUG_RE.match(slug):
        raise HTTPException(400, "Некорректный slug страницы")
    from core.redis_cache import cache_get, cache_key, cache_set
    from database.site_revision import get_site_revision

    rev = await get_site_revision(session)
    ckey = cache_key("web_page", session.info.get("site_schema", "primary"), slug, variant or "", ab or "", rev)
    cached = await cache_get(ckey)
    if isinstance(cached, dict):
        return await _standalone_tariffs(session, WebPageResponse.model_validate(cached))
    current, variants = await _resolve_variant(session, slug, variant, ab_bucket=ab)
    response = await _build_page_response(session, slug, current, variants)
    await cache_set(ckey, response.model_dump(mode="json"), 300)
    return await _standalone_tariffs(session, response)


class WebNotifyRulesPayload(BaseModel):
    rules: list[dict] = []


FIRST_LOGIN_WINDOW = timedelta(hours=24)


def _identity_is_new(identity) -> bool:
    """Первый вход — клиент зарегистрировался меньше суток назад."""
    created_at = getattr(identity, "created_at", None)
    if created_at is None:
        return True
    created = created_at.replace(tzinfo=None) if created_at.tzinfo is not None else created_at
    return datetime.now(timezone.utc).replace(tzinfo=None) - created <= FIRST_LOGIN_WINDOW


@router.get("/api/web/notify-rules")
async def get_web_notify_rules(
    session: AsyncSession = Depends(get_session),
    identity=Depends(verify_identity_designer),
):
    """Свои уведомления сайта: правила, которые админ задал в облаке оформления."""
    from services.web.notify_rules import load_rules

    return {"rules": await load_rules(session)}


@router.put("/api/web/notify-rules")
async def update_web_notify_rules(
    body: WebNotifyRulesPayload,
    session: AsyncSession = Depends(get_session),
    identity=Depends(verify_identity_designer),
):
    """Сохраняет правила своих уведомлений."""
    from services.web.notify_rules import save_rules

    rules = await save_rules(session, body.rules)
    await _audit_web_admin(
        session,
        identity,
        "notify.rules.update",
        entity_type="settings",
        entity_id="WEB_NOTIFY_RULES",
        metadata={"count": len(rules)},
    )
    return {"rules": rules}


@router.post("/api/web/notify-rules/apply")
async def apply_web_notify_rules(
    session: AsyncSession = Depends(get_session),
    identity=Depends(verify_identity_token),
):
    """Прогоняет правила своих уведомлений для текущего клиента: вызывается страницей при открытии."""
    from database import identities as idb
    from services.web.notify_rules import apply_rules_on_login

    user_id = await idb.ensure_billing_user_for_identity(session, identity)
    keys_count = await session.scalar(select(func.count()).select_from(Key).where(Key.user_id == user_id))
    source_code = await session.scalar(select(User.source_code).where(User.id == user_id))
    fired = await apply_rules_on_login(
        session,
        user_id=int(user_id),
        identity_id=str(identity.id),
        first_login=_identity_is_new(identity),
        has_subscription=bool(keys_count),
        source_code=source_code,
    )
    return {"fired": fired}


@router.get(
    "/api/web/pages/{slug}/theme",
    response_model=WebPageThemeResponse,
    description=(
        "Возвращает только theme tokens страницы (без блоков/вариантов). "
        "Используется для fallback-темы cabinet-страниц."
    ),
)
async def get_web_page_theme(
    slug: str,
    variant: str | None = Query(default=None),
    session: AsyncSession = Depends(get_session),
):
    """Возвращает токены темы страницы для резервного оформления кабинета."""
    if not slug or len(slug) > 64 or not _SLUG_RE.match(slug):
        raise HTTPException(400, "Некорректный slug страницы")
    from core.redis_cache import cache_get, cache_key, cache_set
    from database.site_revision import get_site_revision

    rev = await get_site_revision(session)
    ckey = cache_key("web_page", session.info.get("site_schema", "primary"), "theme", slug, variant or "", rev)
    cached = await cache_get(ckey)
    if isinstance(cached, dict):
        return WebPageThemeResponse.model_validate(cached)
    current, _ = await _resolve_variant(session, slug, variant)
    response = WebPageThemeResponse(
        slug=slug,
        variant_key=current.variant_key,
        tokens=dict(current.theme_tokens or {}),
    )
    await cache_set(ckey, response.model_dump(mode="json"), 300)
    return response


@router.put("/api/web/pages/{slug}/theme", response_model=WebPageThemeResponse)
async def update_web_page_theme(
    slug: str,
    body: WebPageThemeUpdate,
    variant: str | None = Query(default=None),
    session: AsyncSession = Depends(get_session),
    identity=Depends(verify_identity_designer),
):
    """Обновляет только theme_tokens страницы (без трогания блоков). Используется для sync темы между страницами."""
    if not slug or len(slug) > 64 or not _SLUG_RE.match(slug):
        raise HTTPException(400, "Некорректный slug страницы")
    current, _ = await _resolve_variant(session, slug, variant)
    cleaned_tokens, replaced = migrate_json_data_uris(body.tokens)
    if replaced:
        logger.info("[Site:Design] Тема страницы «{}»: {} картинок перенесено из данных в файлы", slug, replaced)
    current.theme_tokens = cleaned_tokens
    await session.flush()
    await bump_site_revision(session)
    await _audit_web_admin(
        session,
        identity,
        "page.theme.update",
        entity_type="page",
        entity_id=slug,
        metadata={"variant": current.variant_key},
    )
    return WebPageThemeResponse(
        slug=slug,
        variant_key=current.variant_key,
        tokens=dict(current.theme_tokens or {}),
    )


@router.patch("/api/web/pages/{slug}/theme", response_model=WebPageThemeResponse)
async def patch_web_page_theme(
    slug: str,
    body: WebPageThemeUpdate,
    variant: str | None = Query(default=None),
    session: AsyncSession = Depends(get_session),
    identity=Depends(verify_identity_designer),
):
    if not slug or len(slug) > 64 or not _SLUG_RE.match(slug):
        raise HTTPException(400, "Некорректный slug страницы")
    current, _ = await _resolve_variant(session, slug, variant)
    tokens = dict(current.theme_tokens or {})
    previous_blueprints = tokens.get("customElementBlueprints")
    previous_wiring = tokens.get("customPackWiring")
    tokens.update(body.tokens)
    cleaned_tokens, replaced = migrate_json_data_uris(tokens)
    blueprint_changes = _custom_element_blueprint_changes(
        previous_blueprints,
        cleaned_tokens.get("customElementBlueprints"),
    )
    wiring_change = None
    if "customPackWiring" in body.tokens:
        previous_summary = _custom_element_wiring_summary(previous_wiring)
        next_summary = _custom_element_wiring_summary(cleaned_tokens.get("customPackWiring"))
        if previous_summary != next_summary:
            wiring_change = {"before": previous_summary, "after": next_summary}
    if replaced:
        logger.info("[Site:Design] Тема страницы «{}»: {} картинок перенесено из данных в файлы", slug, replaced)
    current.theme_tokens = cleaned_tokens
    await session.flush()
    await bump_site_revision(session)
    for change in blueprint_changes:
        logger.info(
            "[Site:CustomElement] Blueprint {}: slug={} runtime={} fields={}",
            change["operation"],
            change["slug"],
            change["runtime"] or "unknown",
            change["fields"],
        )
    if wiring_change:
        logger.info("[Site:CustomElement] Wiring updated: {}", wiring_change["after"])
    await _audit_web_admin(
        session,
        identity,
        "page.theme.patch",
        entity_type="page",
        entity_id=slug,
        metadata={
            "variant": current.variant_key,
            "keys": sorted(body.tokens.keys()),
            "custom_element_blueprints": blueprint_changes,
            "custom_element_wiring": wiring_change,
        },
    )
    return WebPageThemeResponse(
        slug=slug,
        variant_key=current.variant_key,
        tokens=dict(current.theme_tokens or {}),
    )


class WebPageTitleUpdate(BaseModel):
    title: str | None = None


@router.get("/api/web/page-titles")
async def list_web_page_titles(
    session: AsyncSession = Depends(get_session),
    _identity=Depends(verify_identity_designer),
):
    """Кастомные заголовки вкладки (токен pageTitle) по всем страницам — для админ-списка «Страницы»."""
    rows = (
        await session.execute(
            select(WebPageVariant.page_slug, WebPageVariant.theme_tokens).where(WebPageVariant.is_active.is_(True))
        )
    ).all()
    titles: dict[str, str] = {}
    for page_slug, tokens in rows:
        value = (tokens or {}).get("pageTitle")
        if isinstance(value, str) and value.strip():
            titles[page_slug] = value.strip()
    return {"titles": titles}


@router.put("/api/web/pages/{slug}/title")
async def update_web_page_title(
    slug: str,
    body: WebPageTitleUpdate,
    variant: str | None = Query(default=None),
    session: AsyncSession = Depends(get_session),
    identity=Depends(verify_identity_designer),
):
    """Кастомный заголовок вкладки браузера для страницы (токен pageTitle). Пусто — сброс к дефолту."""
    if not slug or len(slug) > 64 or not _SLUG_RE.match(slug):
        raise HTTPException(400, "Некорректный slug страницы")
    current, _ = await _resolve_variant(session, slug, variant)
    tokens = dict(current.theme_tokens or {})
    title = (body.title or "").strip()[:255]
    if title:
        tokens["pageTitle"] = title
    else:
        tokens.pop("pageTitle", None)
    current.theme_tokens = tokens
    await session.flush()
    await bump_site_revision(session)
    await _audit_web_admin(
        session,
        identity,
        "page.title.update",
        entity_type="page",
        entity_id=slug,
        metadata={"variant": current.variant_key, "set": bool(title)},
    )
    return {"slug": slug, "title": title or None, "variant_key": current.variant_key}


class PwaIconUpdate(BaseModel):
    url: str | None = None


def _valid_pwa_icon_url(raw: str | None) -> str:
    url = (raw or "").strip()
    if not url:
        return ""
    prefix = "/api/web/uploads/"
    if not url.startswith(prefix) or len(url) > 255 or ".." in url or "\\" in url:
        raise HTTPException(400, "Недопустимый адрес иконки")
    filename = url[len(prefix) :]
    if not re.fullmatch(r"[A-Za-z0-9._-]+", filename):
        raise HTTPException(400, "Недопустимый адрес иконки")
    return url


@router.get("/api/web/pwa-icon")
async def get_pwa_icon(session: AsyncSession = Depends(get_session)):
    current, _ = await _resolve_variant(session, "landing", None)
    tokens = dict(current.theme_tokens or {})
    url = tokens.get("pwaIconUrl")
    return {"url": url if isinstance(url, str) and url.strip() else None}


@router.put("/api/web/pwa-icon")
async def set_pwa_icon(
    body: PwaIconUpdate,
    session: AsyncSession = Depends(get_session),
    identity=Depends(verify_identity_designer),
):
    url = _valid_pwa_icon_url(body.url)
    current, _ = await _resolve_variant(session, "landing", None)
    tokens = dict(current.theme_tokens or {})
    if url:
        tokens["pwaIconUrl"] = url
    else:
        tokens.pop("pwaIconUrl", None)
    current.theme_tokens = tokens
    await session.flush()
    await bump_site_revision(session)
    await _audit_web_admin(
        session, identity, "pwa_icon.set", entity_type="setting", entity_id="pwaIconUrl", metadata={"set": bool(url)}
    )
    return {"url": url or None}


async def _check_navigation(
    request: Request, session: AsyncSession, slug: str, blocks: list[dict], theme_tokens: dict, bucket: int = 0
) -> None:
    """Предупреждает редактор о неоднозначных адресах перед публикацией."""
    from database.web_layout import preview_navigation_conflicts

    conflicts = await preview_navigation_conflicts(
        session,
        slug,
        blocks,
        theme_tokens=theme_tokens,
        ab_bucket=chr(ord("a") + bucket),
        screen_operations=await available_extension_refs(request.app),
    )
    if conflicts:
        raise HTTPException(
            409,
            detail={
                "code": "navigation_conflict",
                "message": "Несколько адресов претендуют на одно назначение",
                "conflicts": conflicts,
            },
        )


@router.put("/api/web/pages/{slug}")
async def update_web_page(
    request: Request,
    slug: str,
    body: WebPageUpdate,
    variant: str | None = Query(default=None),
    minimal: bool = Query(default=False),
    session: AsyncSession = Depends(get_session),
    identity=Depends(verify_identity_designer),
    check_navigation: bool = False,
):
    current, variants = await _resolve_variant(session, slug, variant)
    if check_navigation and current.is_active:
        theme = body.theme.tokens if body.theme is not None else current.theme_tokens
        await _check_navigation(
            request, session, slug, [block.model_dump() for block in body.blocks], theme, variants.index(current)
        )
    overrides = await session.scalar(
        select(WebPageVariant.pack_overrides).where(WebPageVariant.id == current.id).with_for_update()
    )
    previous_blocks_result = await session.execute(
        select(WebPageVariantBlock).where(WebPageVariantBlock.variant_id == current.id)
    )
    previous_blocks = previous_blocks_result.scalars().all()
    await assign_block_ids(session, previous_blocks, body.blocks)
    if overrides:
        current.pack_overrides = retained_variant_overrides(overrides, previous_blocks, body.blocks)
    previous_custom_element_configs = _custom_element_block_configs(previous_blocks)
    next_custom_element_configs = _custom_element_block_configs(body.blocks)
    previous_custom_elements = {key: len(items) for key, items in previous_custom_element_configs.items()}
    next_custom_elements = {key: len(items) for key, items in next_custom_element_configs.items()}
    custom_element_changes = []
    for key in sorted(previous_custom_elements.keys() | next_custom_elements.keys()):
        delta = next_custom_elements.get(key, 0) - previous_custom_elements.get(key, 0)
        if delta == 0:
            continue
        custom_element_changes.append({
            "operation": "placed" if delta > 0 else "removed",
            "slug": key[0][:64],
            "runtime": key[1],
            "count": abs(delta),
        })
    for key in sorted(previous_custom_element_configs.keys() & next_custom_element_configs.keys()):
        previous_items = sorted(previous_custom_element_configs[key], key=lambda item: item[0])
        next_items = sorted(next_custom_element_configs[key], key=lambda item: item[0])
        for previous_item, next_item in zip(previous_items, next_items, strict=False):
            previous_data = previous_item[1]
            next_data = next_item[1]
            changed_fields = sorted(
                _safe_custom_element_log_value(field, 64)
                for field in previous_data.keys() | next_data.keys()
                if field.startswith("customElement") and previous_data.get(field) != next_data.get(field)
            )[:50]
            if changed_fields:
                custom_element_changes.append({
                    "operation": "configured",
                    "slug": key[0][:64],
                    "runtime": key[1],
                    "fields": changed_fields,
                })
    custom_element_changes = custom_element_changes[:100]
    await session.execute(delete(WebPageVariantBlock).where(WebPageVariantBlock.variant_id == current.id))

    total_replaced = 0
    for block in body.blocks:
        cleaned_data, replaced = migrate_json_data_uris(block.data)
        total_replaced += replaced
        session.add(
            WebPageVariantBlock(
                id=block.id,
                variant_id=current.id,
                order=block.order,
                type=block.type,
                data=cleaned_data,
            )
        )

    if body.theme is not None:
        cleaned_theme, theme_replaced = migrate_json_data_uris(body.theme.tokens)
        total_replaced += theme_replaced
        current.theme_tokens = cleaned_theme

    if total_replaced:
        logger.info("[Site:Design] Страница «{}»: {} картинок перенесено из данных в файлы", slug, total_replaced)

    await session.flush()
    await bump_site_revision(session)
    for change in custom_element_changes:
        logger.info(
            "[Site:CustomElement] Страница {}: {} slug={} runtime={} count={} fields={}",
            slug,
            change["operation"],
            change["slug"],
            change["runtime"] or "unknown",
            change.get("count", 1),
            change.get("fields", []),
        )
    await _audit_web_admin(
        session,
        identity,
        "page.update",
        entity_type="page",
        entity_id=slug,
        metadata={
            "variant": current.variant_key,
            "blocks": len(body.blocks),
            "custom_element_changes": custom_element_changes,
        },
    )
    refreshed_variants = await _list_variants(session, slug)
    refreshed_current = next((item for item in refreshed_variants if item.id == current.id), current)
    if minimal:
        active = next((item for item in refreshed_variants if item.is_active), refreshed_current)
        return WebPageSaveResponse(
            slug=slug,
            variant_key=refreshed_current.variant_key,
            active_variant_key=active.variant_key,
            variants=[_variant_summary(item) for item in refreshed_variants],
        )
    return await _build_page_response(session, slug, refreshed_current, refreshed_variants)


class RestoredPage(WebPageUpdate):
    theme: WebTheme


class WebRestoreRequest(BaseModel):
    pages: dict[str, RestoredPage] = Field(min_length=1)
    flows: list[FlowCreate] | None = None
    current_slug: str | None = None


@router.post(
    "/api/web/pages/restore", response_model=WebPageResponse | None, dependencies=[Depends(track_restore_uploads)]
)
async def restore_web_pages(
    request: Request,
    body: WebRestoreRequest,
    session: AsyncSession = Depends(get_session),
    identity=Depends(verify_identity_designer),
):
    """Восстанавливает опубликованные варианты и сценарии в одной транзакции."""
    if any(len(slug) > 64 or not _SLUG_RE.fullmatch(slug) for slug in body.pages):
        raise HTTPException(422, "Недопустимый адрес страницы в резервной копии")
    if body.flows is not None:
        await restore_flows(session, body.flows)

    existing = set(await session.scalars(select(WebPage.slug).where(WebPage.slug.in_(body.pages))))
    current = None
    for slug, page in sorted(body.pages.items()):
        if slug not in existing:
            await create_web_page(WebPageCreateBody(slug=slug), session, identity)
        saved = await update_web_page(
            request, slug, page, variant=None, minimal=slug != body.current_slug, session=session, identity=identity
        )
        if slug == body.current_slug:
            current = saved
    return current


@router.get("/api/web/pages/{slug}/variants", response_model=WebPageVariantsResponse)
async def get_web_page_variants(
    slug: str,
    variant: str | None = Query(default=None),
    session: AsyncSession = Depends(get_session),
):
    try:
        current, variants = await _resolve_variant(session, slug, variant)
    except HTTPException:
        raise
    except Exception as exc:
        from logger import logger

        logger.warning("[Site:Design] Не удалось разобрать варианты страницы «{}»: {}", slug, exc)
        raise HTTPException(status_code=404, detail="Страница или вариант не найдены") from exc
    active = next((item for item in variants if item.is_active), current)
    return WebPageVariantsResponse(
        slug=slug,
        active_variant_key=active.variant_key,
        current_variant_key=current.variant_key,
        variants=[_variant_summary(item) for item in variants],
    )


@router.post("/api/web/pages/{slug}/variants", response_model=WebPageVariantCreated, response_model_exclude_none=True)
async def create_web_page_variant(
    slug: str,
    body: WebPageVariantCreate,
    session: AsyncSession = Depends(get_session),
    identity=Depends(verify_identity_designer),
):
    source_variant, variants = await _resolve_variant(session, slug, body.from_variant_key)
    existing_keys = {variant.variant_key for variant in variants}
    variant_key = _generate_variant_key(existing_keys, body.key, body.name)
    if variant_key in existing_keys:
        raise HTTPException(400, "Вариант с таким ключом уже существует")

    variant_name = _normalize_variant_name(body.name, f"Вариант {len(variants) + 1}")
    options = await session.scalar(
        select(WebPageVariant.pack_overrides).where(WebPageVariant.id == source_variant.id).with_for_update(read=True)
    )
    source_blocks = await _get_variant_blocks(session, source_variant.id)
    block_ids = {block.id: str(uuid.uuid4()) for block in source_blocks}
    new_variant = WebPageVariant(
        page_slug=slug,
        variant_key=variant_key,
        name=variant_name,
        is_active=False,
        theme_tokens=dict(source_variant.theme_tokens or {}),
        pack_overrides=copied_variant_overrides(options, block_ids),
    )
    session.add(new_variant)
    await session.flush()

    for block in source_blocks:
        session.add(
            WebPageVariantBlock(
                id=block_ids[block.id],
                variant_id=new_variant.id,
                order=block.order,
                type=block.type,
                data=block.data,
            )
        )
    await session.flush()
    await bump_site_revision(session)
    await _audit_web_admin(
        session, identity, "variant.create", entity_type="page", entity_id=slug, metadata={"variant": variant_key}
    )

    refreshed = await _list_variants(session, slug)
    return WebPageVariantCreated(
        slug=slug,
        active_variant_key=next((item.variant_key for item in refreshed if item.is_active), DEFAULT_VARIANT_KEY),
        current_variant_key=new_variant.variant_key,
        block_ids=block_ids if options and any(any(scopes) for scopes in options.values()) else None,
        variants=[_variant_summary(item) for item in refreshed],
    )


@router.patch("/api/web/pages/{slug}/variants/{variant_key}", response_model=WebPageVariantsResponse)
async def update_web_page_variant(
    request: Request,
    slug: str,
    variant_key: str,
    body: WebPageVariantUpdate,
    session: AsyncSession = Depends(get_session),
    identity=Depends(verify_identity_designer),
    check_navigation: bool = False,
):
    current, variants = await _resolve_variant(session, slug, variant_key)
    if check_navigation and body.make_active is True:
        blocks = await _get_variant_blocks(session, current.id)
        await _check_navigation(request, session, slug, [block.model_dump() for block in blocks], current.theme_tokens)
    if body.name is not None:
        current.name = _normalize_variant_name(body.name, current.name or current.variant_key)
    if body.make_active is True:
        variants = await _set_active_variant(session, slug, current.variant_key)
        current = next((item for item in variants if item.variant_key == current.variant_key), current)
    else:
        await session.flush()
        variants = await _list_variants(session, slug)

    await bump_site_revision(session)
    await _audit_web_admin(
        session,
        identity,
        "variant.update",
        entity_type="page",
        entity_id=slug,
        metadata={"variant": current.variant_key, "make_active": body.make_active is True},
    )
    active = next((item for item in variants if item.is_active), current)
    return WebPageVariantsResponse(
        slug=slug,
        active_variant_key=active.variant_key,
        current_variant_key=current.variant_key,
        variants=[_variant_summary(item) for item in variants],
    )


@router.delete("/api/web/pages/{slug}/variants/{variant_key}", response_model=WebPageVariantsResponse)
async def delete_web_page_variant(
    slug: str,
    variant_key: str,
    session: AsyncSession = Depends(get_session),
    identity=Depends(verify_identity_designer),
):
    current, variants = await _resolve_variant(session, slug, variant_key)
    if len(variants) <= 1:
        raise HTTPException(400, "Нельзя удалить единственный вариант страницы")

    replacement = next((item for item in variants if item.variant_key != current.variant_key), None)
    await session.execute(delete(WebPageVariant).where(WebPageVariant.id == current.id))
    await session.flush()

    if current.is_active and replacement is not None:
        replacement_variants = await _set_active_variant(session, slug, replacement.variant_key)
    else:
        replacement_variants = await _list_variants(session, slug)

    await bump_site_revision(session)
    await _audit_web_admin(
        session,
        identity,
        "variant.delete",
        entity_type="page",
        entity_id=slug,
        metadata={"variant": current.variant_key},
    )
    current_variant_key = replacement.variant_key if replacement is not None else DEFAULT_VARIANT_KEY
    active_variant_key = next(
        (item.variant_key for item in replacement_variants if item.is_active),
        current_variant_key,
    )
    return WebPageVariantsResponse(
        slug=slug,
        active_variant_key=active_variant_key,
        current_variant_key=current_variant_key,
        variants=[_variant_summary(item) for item in replacement_variants],
    )


@router.post("/api/web/upload", response_model=WebUploadResponse)
async def upload_media(
    file: Annotated[UploadFile, File()],
    identity=Depends(verify_identity_designer),
):
    """Загружает изображение или видео для блоков сайта и возвращает локальный адрес."""
    if not file.filename or "." not in file.filename:
        raise HTTPException(400, "Файл должен иметь расширение")
    ext = Path(file.filename).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            400,
            f"Разрешены только: {', '.join(sorted(ALLOWED_EXTENSIONS))}",
        )
    if file.content_type:
        allowed_types = EXTENSION_CONTENT_TYPES.get(ext)
        if allowed_types and file.content_type.lower() not in allowed_types:
            raise HTTPException(
                400,
                f"Тип файла ({file.content_type}) не соответствует расширению ({ext})",
            )
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    file_data = await file.read(MAX_FILE_SIZE + 1)
    if len(file_data) > MAX_FILE_SIZE:
        raise HTTPException(413, f"Размер файла не более {MAX_FILE_SIZE // (1024 * 1024)} МБ")
    if not file_data:
        raise HTTPException(400, "Пустой файл")
    name = f"{uuid.uuid4().hex}{ext}"
    path = UPLOAD_DIR / name
    if ext == ".svg":
        file_data = _sanitize_svg(file_data)
    elif ext in _IMAGE_RESIZE_EXTENSIONS:
        from core.executor import run_cpu
        from utils.cpu_tasks import optimize_image_bytes

        file_data = await run_cpu(optimize_image_bytes, file_data, ext)
    await run_io(Path(path).write_bytes, file_data)
    url = f"/api/web/uploads/{name}"
    logger.info(
        "[Site:Files] Админ {} загрузил файл {} → {} ({} байт)",
        identity.id,
        file.filename,
        name,
        len(file_data),
    )
    return WebUploadResponse(url=url)


class CustomElementBuildCreate(BaseModel):
    label: str = ""
    slug: str = ""
    runtime: str = "react-component"
    source_kind: str = "inline-code"
    source_value: str = ""
    export_name: str = "default"
    props_schema_text: str = ""
    sample_props_text: str = ""
    events_text: str = ""
    notes: str = ""
    upload_meta: dict | None = None


class CustomElementBuildUpdate(BaseModel):
    status: str | None = None
    summary: str | None = None
    next_steps: list[str] | None = None
    artifact: dict | None = None
    upload_meta: dict | None = None
    worker_id: str | None = None


def _plugin_builder_token() -> str:
    try:
        from core.settings.web_config import WEB_CONFIG

        token = str((WEB_CONFIG or {}).get("PLUGIN_BUILDER_TOKEN") or "").strip()
        if token:
            return token
    except Exception as exc:
        logger.debug("[Site] Не удалось получить настройки сборщика ({})", type(exc).__name__)
    try:
        from settings.config import PLUGIN_BUILDER_TOKEN

        return str(PLUGIN_BUILDER_TOKEN or "").strip()
    except Exception:
        return ""


async def verify_custom_element_builder(
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    expected_token = _plugin_builder_token()
    authorization = request.headers.get("authorization", "")
    match = re.fullmatch(r"Bearer\s+(.+)", authorization.strip(), re.IGNORECASE)
    supplied_token = match.group(1).strip() if match else ""
    if expected_token and supplied_token and hmac.compare_digest(supplied_token.encode(), expected_token.encode()):
        return None
    return await verify_identity_designer(request, session)


def _build_to_dict(b: WebCustomElementBuild) -> dict:
    return {
        "id": b.id,
        "label": b.label,
        "slug": b.slug,
        "runtime": b.runtime,
        "sourceKind": b.source_kind,
        "sourceValue": b.source_value,
        "exportName": b.export_name,
        "propsSchemaText": b.props_schema_text,
        "samplePropsText": b.sample_props_text,
        "eventsText": b.events_text,
        "notes": b.notes,
        "status": b.status,
        "summary": b.summary,
        "nextSteps": b.next_steps or [],
        "artifact": b.artifact,
        "upload": b.upload_meta,
        "workerId": b.worker_id,
        "workerClaimedAt": b.worker_claimed_at.isoformat() if b.worker_claimed_at else None,
        "completedAt": b.completed_at.isoformat() if b.completed_at else None,
        "createdAt": b.created_at.isoformat() if b.created_at else None,
        "updatedAt": b.updated_at.isoformat() if b.updated_at else None,
    }


@router.get("/api/web/custom-element-builds")
@router.get("/custom-element-builds")
async def list_custom_element_builds(
    session: AsyncSession = Depends(get_session),
    _identity=Depends(verify_custom_element_builder),
):
    result = await session.execute(select(WebCustomElementBuild).order_by(WebCustomElementBuild.created_at.desc()))
    builds = result.scalars().all()
    return [_build_to_dict(b) for b in builds]


@router.post("/api/web/custom-element-builds")
@router.post("/custom-element-builds")
async def create_custom_element_build(
    body: CustomElementBuildCreate,
    session: AsyncSession = Depends(get_session),
    _identity=Depends(verify_custom_element_builder),
):
    build = WebCustomElementBuild(
        id=str(uuid.uuid4()),
        label=body.label,
        slug=body.slug,
        runtime=body.runtime,
        source_kind=body.source_kind,
        source_value=body.source_value,
        export_name=body.export_name,
        props_schema_text=body.props_schema_text,
        sample_props_text=body.sample_props_text,
        events_text=body.events_text,
        notes=body.notes,
        upload_meta=body.upload_meta,
        status="queued",
    )
    session.add(build)
    await session.flush()
    logger.info(
        "[Site:CustomElement] Build queued: id={} slug={} runtime={} source_kind={}",
        build.id,
        _safe_custom_element_log_value(build.slug, 64),
        _safe_custom_element_log_value(build.runtime, 40),
        _safe_custom_element_log_value(build.source_kind, 40),
    )
    return _build_to_dict(build)


@router.get("/api/web/custom-element-builds/{build_id}")
@router.get("/custom-element-builds/{build_id}")
async def get_custom_element_build(
    build_id: str,
    session: AsyncSession = Depends(get_session),
    _identity=Depends(verify_custom_element_builder),
):
    build = await session.get(WebCustomElementBuild, build_id)
    if not build:
        raise HTTPException(404, "Build not found")
    return _build_to_dict(build)


@router.patch("/api/web/custom-element-builds/{build_id}")
@router.patch("/custom-element-builds/{build_id}")
async def update_custom_element_build(
    build_id: str,
    body: CustomElementBuildUpdate,
    session: AsyncSession = Depends(get_session),
    _identity=Depends(verify_custom_element_builder),
):
    build = await session.get(WebCustomElementBuild, build_id)
    if not build:
        raise HTTPException(404, "Build not found")
    previous_status = build.status
    if body.status is not None:
        build.status = body.status
    if body.summary is not None:
        build.summary = body.summary
    if body.next_steps is not None:
        build.next_steps = body.next_steps
    if body.artifact is not None:
        build.artifact = body.artifact
    if body.upload_meta is not None:
        build.upload_meta = body.upload_meta
    if body.worker_id is not None:
        build.worker_id = body.worker_id
    await session.flush()
    if build.status != previous_status:
        log_method = logger.warning if build.status in {"failed", "error"} else logger.info
        log_method(
            "[Site:CustomElement] Build status changed: id={} slug={} runtime={} {} → {}",
            build.id,
            _safe_custom_element_log_value(build.slug, 64),
            _safe_custom_element_log_value(build.runtime, 40),
            _safe_custom_element_log_value(previous_status, 40),
            _safe_custom_element_log_value(build.status, 40),
        )
    return _build_to_dict(build)


@router.delete("/api/web/custom-element-builds/{build_id}")
@router.delete("/custom-element-builds/{build_id}")
async def delete_custom_element_build(
    build_id: str,
    session: AsyncSession = Depends(get_session),
    _identity=Depends(verify_custom_element_builder),
):
    build = await session.get(WebCustomElementBuild, build_id)
    if not build:
        raise HTTPException(404, "Build not found")
    await session.delete(build)
    await session.flush()
    logger.info(
        "[Site:CustomElement] Build deleted: id={} slug={} runtime={} status={}",
        build.id,
        _safe_custom_element_log_value(build.slug, 64),
        _safe_custom_element_log_value(build.runtime, 40),
        _safe_custom_element_log_value(build.status, 40),
    )
    return {"ok": True}


_SENSITIVE_KEY_RE = re.compile(
    r"(token|password|secret|api[_-]?key|authorization|cookie|session|auth|credential|bearer|pass|passwd|access[_-]?token|refresh[_-]?token|phone|email|hash|private|pin)",
    re.IGNORECASE,
)
_REDACTED = "[redacted]"
_MAX_REDACT_DEPTH = 6


def _redact_sensitive(value, depth: int = 0):
    if depth >= _MAX_REDACT_DEPTH:
        return _REDACTED
    if isinstance(value, dict):
        return {
            k: (_REDACTED if isinstance(k, str) and _SENSITIVE_KEY_RE.search(k) else _redact_sensitive(v, depth + 1))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_redact_sensitive(v, depth + 1) for v in value[:100]]
    if isinstance(value, str) and len(value) > 2000:
        return value[:2000] + "…"
    return value


class FlowEventBatch(BaseModel):
    events: list[dict]


@router.post("/api/web/analytics/flow-events")
@router.post("/analytics/flow-events")
async def ingest_flow_events(
    body: FlowEventBatch,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    try:
        from api.v2.routes.auth._common import _client_ip
        from core.rate_limit import check_and_increment
        from core.redis_cache import cache_incr_checked

        ip = _client_ip(request) or "unknown"
        count, redis_ok = await cache_incr_checked(f"analytics_rate:{ip}", 60)
        if not redis_ok:
            count = check_and_increment(f"analytics_rate:{ip}", 60, 60)
        if count > 60:
            raise HTTPException(status_code=429, detail="Too many events")
    except HTTPException:
        raise
    except Exception as exc:
        logger.debug("[Site] Не удалось проверить частоту событий аналитики ({})", type(exc).__name__)
    server_identity = await _identity_from_cookie(session, request)
    if server_identity is not None and getattr(server_identity, "is_admin", False):
        return {"ingested": 0}
    server_authenticated = server_identity is not None
    valid_flows = await _known_flow_ids(session)
    created = 0
    for raw in body.events[:100]:
        flow_id = str(raw.get("flowId", ""))[:64]
        node_id = str(raw.get("nodeId", ""))[:64]
        event_type = str(raw.get("eventType", ""))[:32]
        if not flow_id or not node_id or not event_type:
            continue
        if valid_flows and flow_id not in valid_flows:
            continue
        metadata = raw.get("collectedDataSnapshot")
        if isinstance(metadata, dict):
            metadata = _redact_sensitive(metadata)
        else:
            metadata = None
        ev = WebFlowEvent(
            id=str(uuid.uuid4()),
            flow_id=flow_id,
            node_id=node_id,
            node_type=str(raw.get("nodeType", ""))[:32],
            event_type=event_type,
            ab_variant=(str(raw.get("abVariant"))[:16] if raw.get("abVariant") else None),
            device=(str(raw.get("device"))[:16] if raw.get("device") else None),
            locale=(str(raw.get("locale"))[:8] if raw.get("locale") else None),
            authenticated=server_authenticated,
            event_metadata=metadata,
        )
        session.add(ev)
        created += 1
    return {"ingested": created}


@router.get("/api/web/analytics/flow-funnel/{flow_id}")
@router.get("/analytics/flow-funnel/{flow_id}")
async def get_flow_funnel(
    flow_id: str,
    days: int = Query(default=30, ge=1, le=365),
    session: AsyncSession = Depends(get_session),
    _identity=Depends(verify_identity_designer),
):
    since = datetime.now(timezone.utc) - timedelta(days=days)
    rows = (
        await session.execute(
            select(
                WebFlowEvent.node_id,
                WebFlowEvent.node_type,
                WebFlowEvent.event_type,
                func.count().label("cnt"),
            )
            .where(WebFlowEvent.flow_id == flow_id)
            .where(WebFlowEvent.created_at >= since)
            .group_by(WebFlowEvent.node_id, WebFlowEvent.node_type, WebFlowEvent.event_type)
        )
    ).all()

    nodes: dict[str, dict] = {}
    for node_id, node_type, event_type, cnt in rows:
        if node_id not in nodes:
            nodes[node_id] = {"nodeId": node_id, "nodeType": node_type, "entered": 0, "exited": 0, "completed": 0}
        if event_type == "flow_step_entered":
            nodes[node_id]["entered"] = cnt
        elif event_type == "flow_step_exited":
            nodes[node_id]["exited"] = cnt
        elif event_type == "flow_completed":
            nodes[node_id]["completed"] = cnt

    flow = await session.get(WebFlow, flow_id)
    if flow and flow.nodes:
        node_order = {n["id"]: i for i, n in enumerate(flow.nodes) if isinstance(n, dict)}
    else:
        node_order = {}

    funnel = sorted(nodes.values(), key=lambda n: node_order.get(n["nodeId"], 999))

    for i, node in enumerate(funnel):
        prev_entered = funnel[i - 1]["entered"] if i > 0 else node["entered"]
        node["dropOff"] = round((1 - node["entered"] / prev_entered) * 100, 1) if prev_entered > 0 else 0

    return {"flowId": flow_id, "days": days, "funnel": funnel}


async def _trackable_page_slugs(session: AsyncSession) -> set[str]:
    rows = await session.execute(
        select(WebPageVariant.page_slug)
        .join(WebPageVariantBlock, WebPageVariantBlock.variant_id == WebPageVariant.id)
        .distinct()
    )
    return {slug for (slug,) in rows.all()} | set(KNOWN_PAGE_SLUGS)


async def _known_flow_ids(session: AsyncSession) -> set[str]:
    rows = await session.execute(select(WebFlow.id))
    return {fid for (fid,) in rows.all()}


class PageViewBatch(BaseModel):
    views: list[dict]


@router.post("/api/web/analytics/page-views")
@router.post("/analytics/page-views")
async def ingest_page_views(
    body: PageViewBatch,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    try:
        from api.v2.routes.auth._common import _client_ip
        from core.rate_limit import check_and_increment
        from core.redis_cache import cache_incr_checked

        ip = _client_ip(request) or "unknown"
        count, redis_ok = await cache_incr_checked(f"analytics_pv_rate:{ip}", 60)
        if not redis_ok:
            count = check_and_increment(f"analytics_pv_rate:{ip}", 60, 120)
        if count > 120:
            raise HTTPException(status_code=429, detail="Too many events")
    except HTTPException:
        raise
    except Exception as exc:
        logger.debug("[Site] Не удалось проверить частоту запросов событий ({})", type(exc).__name__)
    server_identity = await _identity_from_cookie(session, request)
    if server_identity is not None and getattr(server_identity, "is_admin", False):
        return {"ingested": 0}
    server_authenticated = server_identity is not None
    valid_slugs = await _trackable_page_slugs(session)
    created = 0
    for raw in body.views[:50]:
        visitor_id = str(raw.get("visitorId", ""))[:36].strip()
        page_slug = str(raw.get("pageSlug", ""))[:64].strip()
        if not visitor_id or not page_slug or page_slug not in valid_slugs:
            continue
        pv = WebPageView(
            id=str(uuid.uuid4()),
            visitor_id=visitor_id,
            page_slug=page_slug,
            referrer=(str(raw.get("referrer"))[:255] if raw.get("referrer") else None),
            tracking_code=normalize_campaign(raw.get("trackingCode")),
            utm_source=(str(raw.get("utmSource"))[:64] if raw.get("utmSource") else None),
            utm_medium=(str(raw.get("utmMedium"))[:64] if raw.get("utmMedium") else None),
            utm_campaign=(str(raw.get("utmCampaign"))[:64] if raw.get("utmCampaign") else None),
            utm_content=(str(raw.get("utmContent"))[:64] if raw.get("utmContent") else None),
            utm_term=(str(raw.get("utmTerm"))[:64] if raw.get("utmTerm") else None),
            device=(str(raw.get("device"))[:16] if raw.get("device") else None),
            locale=(str(raw.get("locale"))[:8] if raw.get("locale") else None),
            authenticated=server_authenticated,
            source=((lambda s: s if s in ("webapp", "pwa") else "web")(str(raw.get("source") or "").strip().lower())),
            ab_variant=(str(raw.get("abVariant"))[:16] if raw.get("abVariant") else None),
        )
        session.add(pv)
        if server_identity is not None:
            session.add(
                AuditEvent(
                    event_type="web_page_viewed",
                    channel="api",
                    actor_identity_id=server_identity.id,
                    path_or_handler=page_slug,
                    metadata_={"page_slug": page_slug, "origin": pv.source},
                )
            )
        created += 1
    return {"ingested": created}


@router.delete("/api/web/analytics/page-views")
@router.delete("/analytics/page-views")
async def reset_analytics_page_views(
    session: AsyncSession = Depends(get_session),
    _identity=Depends(verify_identity_designer),
):
    """Очищает накопленные просмотры страниц."""
    result = await session.execute(delete(WebPageView))
    await _audit_web_admin(
        session,
        _identity,
        "analytics.reset",
        entity_type="analytics",
        entity_id="page_views",
        metadata={"deleted": int(result.rowcount or 0)},
    )
    return {"deleted": int(result.rowcount or 0)}


@router.get("/api/web/analytics/overview")
@router.get("/analytics/overview")
async def get_analytics_overview(
    days: int = Query(default=30, ge=1, le=365),
    session: AsyncSession = Depends(get_session),
    _identity=Depends(verify_identity_designer),
):
    from database.models import (
        CouponUsage,
        GiftUsage,
        Identity,
        Key,
        Payment,
        Referral,
        Tariff,
        TrackingSource,
        User,
    )

    since = datetime.now(timezone.utc) - timedelta(days=days)
    since_naive = since.replace(tzinfo=None)

    real_income = Payment.payment_system.notin_(PAYMENT_SYSTEMS_EXCLUDED)

    day_col = func.date_trunc("day", WebPageView.created_at).label("day")
    daily_rows = (
        await session.execute(
            select(
                day_col,
                func.count().label("views"),
                func.count(func.distinct(WebPageView.visitor_id)).label("visitors"),
            )
            .where(WebPageView.created_at >= since)
            .group_by(day_col)
            .order_by(day_col)
        )
    ).all()

    totals_row = (
        await session.execute(
            select(
                func.count().label("views"),
                func.count(func.distinct(WebPageView.visitor_id)).label("visitors"),
            ).where(WebPageView.created_at >= since)
        )
    ).first()

    source_rows = (
        await session.execute(
            select(
                WebPageView.source,
                func.count().label("views"),
                func.count(func.distinct(WebPageView.visitor_id)).label("visitors"),
            )
            .where(WebPageView.created_at >= since)
            .group_by(WebPageView.source)
        )
    ).all()
    src_split = {
        "webapp": {"views": 0, "visitors": 0},
        "pwa": {"views": 0, "visitors": 0},
        "web": {"views": 0, "visitors": 0},
    }
    for s_row in source_rows:
        key = s_row.source if s_row.source in ("webapp", "pwa") else "web"
        src_split[key]["views"] += int(s_row.views or 0)
        src_split[key]["visitors"] += int(s_row.visitors or 0)

    daily_src_rows = (
        await session.execute(
            select(
                day_col,
                WebPageView.source,
                func.count().label("views"),
                func.count(func.distinct(WebPageView.visitor_id)).label("visitors"),
            )
            .where(WebPageView.created_at >= since)
            .group_by(day_col, WebPageView.source)
            .order_by(day_col)
        )
    ).all()
    daily_web: dict[str, dict[str, int]] = {}
    daily_webapp: dict[str, dict[str, int]] = {}
    daily_pwa: dict[str, dict[str, int]] = {}
    for d_row in daily_src_rows:
        d_key = d_row.day.strftime("%Y-%m-%d")
        bucket = daily_webapp if (d_row.source == "webapp") else (daily_pwa if (d_row.source == "pwa") else daily_web)
        cur = bucket.setdefault(d_key, {"views": 0, "visitors": 0})
        cur["views"] += int(d_row.views or 0)
        cur["visitors"] += int(d_row.visitors or 0)

    top_pages = (
        await session.execute(
            select(
                WebPageView.page_slug,
                func.count().label("views"),
                func.count(func.distinct(WebPageView.visitor_id)).label("visitors"),
            )
            .where(WebPageView.created_at >= since)
            .group_by(WebPageView.page_slug)
            .order_by(func.count().desc())
            .limit(10)
        )
    ).all()

    referrers = (
        await session.execute(
            select(
                WebPageView.referrer,
                func.count(func.distinct(WebPageView.visitor_id)).label("visitors"),
            )
            .where(WebPageView.created_at >= since)
            .where(WebPageView.referrer.isnot(None))
            .group_by(WebPageView.referrer)
            .order_by(func.count(func.distinct(WebPageView.visitor_id)).desc())
            .limit(10)
        )
    ).all()

    devices = (
        await session.execute(
            select(
                WebPageView.device,
                func.count(func.distinct(WebPageView.visitor_id)).label("visitors"),
            )
            .where(WebPageView.created_at >= since)
            .group_by(WebPageView.device)
            .order_by(func.count(func.distinct(WebPageView.visitor_id)).desc())
        )
    ).all()

    ab_rows = (
        await session.execute(
            select(
                WebPageView.ab_variant,
                func.count().label("views"),
                func.count(func.distinct(WebPageView.visitor_id)).label("visitors"),
            )
            .where(WebPageView.created_at >= since)
            .where(WebPageView.ab_variant.isnot(None))
            .group_by(WebPageView.ab_variant)
            .order_by(WebPageView.ab_variant)
        )
    ).all()
    ab_checkout = dict(
        (
            await session.execute(
                select(WebPageView.ab_variant, func.count(func.distinct(WebPageView.visitor_id)))
                .where(WebPageView.created_at >= since)
                .where(WebPageView.page_slug == "checkout")
                .where(WebPageView.ab_variant.isnot(None))
                .group_by(WebPageView.ab_variant)
            )
        ).all()
    )

    checkout_visitors = (
        await session.scalar(
            select(func.count(func.distinct(WebPageView.visitor_id)))
            .where(WebPageView.created_at >= since)
            .where(WebPageView.page_slug == "checkout")
        )
    ) or 0

    login_visitors = (
        await session.scalar(
            select(func.count(func.distinct(WebPageView.visitor_id)))
            .where(WebPageView.created_at >= since)
            .where(WebPageView.page_slug == "login")
        )
    ) or 0

    errors_unresolved = (
        await session.scalar(select(func.count()).select_from(WebErrorReport).where(WebErrorReport.resolved.is_(False)))
    ) or 0
    errors_new = (
        await session.scalar(
            select(func.count()).select_from(WebErrorReport).where(WebErrorReport.first_seen_at >= since)
        )
    ) or 0
    top_errors_rows = (
        await session.execute(
            select(
                WebErrorReport.error_name,
                WebErrorReport.error_message,
                WebErrorReport.count,
                WebErrorReport.last_seen_at,
            )
            .where(WebErrorReport.resolved.is_(False))
            .order_by(WebErrorReport.count.desc())
            .limit(5)
        )
    ).all()

    registrations = (
        await session.scalar(select(func.count()).select_from(Identity).where(Identity.created_at >= since_naive))
    ) or 0
    registrations_tg = (
        await session.scalar(
            select(func.count())
            .select_from(Identity)
            .where(Identity.created_at >= since_naive, Identity.tg_id.isnot(None))
        )
    ) or 0
    registrations_web = int(registrations) - int(registrations_tg)

    web_payment_marker = or_(
        Payment.metadata_["origin"].astext.in_(WEB_ORIGINS),
        and_(
            Payment.metadata_["origin"].astext.is_(None),
            Payment.metadata_["payment_flow"].astext.isnot(None),
        ),
    )
    payments_row = (
        await session.execute(
            select(
                func.count().label("cnt"),
                func.count(func.distinct(Payment.user_id)).label("payers"),
                func.coalesce(func.sum(Payment.amount), 0).label("revenue"),
            )
            .where(Payment.created_at >= since_naive)
            .where(Payment.status == "success")
            .where(real_income)
            .where(web_payment_marker)
        )
    ).first()

    all_payments_row = (
        await session.execute(
            select(
                func.count().label("cnt"),
                func.coalesce(func.sum(Payment.amount), 0).label("revenue"),
            )
            .where(Payment.created_at >= since_naive)
            .where(Payment.status == "success")
            .where(real_income)
        )
    ).first()

    active_keys = (
        await session.scalar(
            select(func.count())
            .select_from(Key)
            .where(Key.expiry_time > int(datetime.now(timezone.utc).timestamp() * 1000))
        )
    ) or 0

    reg_day_col = func.date_trunc("day", Identity.created_at).label("day")
    daily_reg_rows = (
        await session.execute(
            select(reg_day_col, func.count().label("cnt"))
            .where(Identity.created_at >= since_naive)
            .group_by(reg_day_col)
            .order_by(reg_day_col)
        )
    ).all()

    pay_day_col = func.date_trunc("day", Payment.created_at).label("day")
    daily_pay_rows = (
        await session.execute(
            select(
                pay_day_col,
                func.count().label("cnt"),
                func.coalesce(func.sum(Payment.amount), 0).label("revenue"),
                func.count().filter(web_payment_marker).label("site_cnt"),
                func.coalesce(func.sum(Payment.amount).filter(web_payment_marker), 0).label("site_revenue"),
            )
            .where(Payment.created_at >= since_naive)
            .where(Payment.status == "success")
            .where(real_income)
            .group_by(pay_day_col)
            .order_by(pay_day_col)
        )
    ).all()

    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    int(since.timestamp() * 1000)

    bot_users_total = (
        await session.scalar(select(func.count()).select_from(User).where(User.created_at >= since_naive))
    ) or 0
    bot_user_day = func.date_trunc("day", User.created_at).label("day")
    daily_bot_rows = (
        await session.execute(
            select(bot_user_day, func.count().label("cnt"))
            .where(User.created_at >= since_naive)
            .group_by(bot_user_day)
            .order_by(bot_user_day)
        )
    ).all()

    src_name_map = dict((await session.execute(select(TrackingSource.code, TrackingSource.name))).all())
    bot_source_rows = (
        await session.execute(
            select(User.source_code, func.count().label("cnt"))
            .where(User.created_at >= since_naive)
            .group_by(User.source_code)
            .order_by(func.count().desc())
            .limit(8)
        )
    ).all()

    method_col = func.lower(func.coalesce(Payment.payment_system, "unknown")).label("method")
    method_rows = (
        await session.execute(
            select(
                method_col,
                func.count().label("cnt"),
                func.coalesce(func.sum(Payment.amount), 0).label("rev"),
            )
            .where(Payment.created_at >= since_naive)
            .where(Payment.status == "success")
            .where(real_income)
            .group_by(method_col)
            .order_by(func.count().desc())
        )
    ).all()

    all_payers = (
        await session.scalar(
            select(func.count(func.distinct(Payment.user_id)))
            .where(Payment.created_at >= since_naive)
            .where(Payment.status == "success")
            .where(real_income)
        )
    ) or 0
    first_pay_sq = (
        select(Payment.user_id, func.min(Payment.created_at).label("first"))
        .where(Payment.status == "success")
        .where(real_income)
        .group_by(Payment.user_id)
    ).subquery()
    new_buyers = (
        await session.scalar(select(func.count()).select_from(first_pay_sq).where(first_pay_sq.c.first >= since_naive))
    ) or 0
    total_revenue = float(all_payments_row.revenue or 0) if all_payments_row else 0.0

    coupons_used = (
        await session.scalar(select(func.count()).select_from(CouponUsage).where(CouponUsage.used_at >= since_naive))
    ) or 0
    gifts_used = (
        await session.scalar(select(func.count()).select_from(GiftUsage).where(GiftUsage.used_at >= since_naive))
    ) or 0
    referrals_cnt = (
        await session.scalar(
            select(func.count())
            .select_from(Referral)
            .join(User, Referral.referred_user_id == User.id)
            .where(User.created_at >= since_naive)
        )
    ) or 0

    from database.subscription_events import get_retention_metrics, get_subscription_dynamics

    sub_dynamics = await get_subscription_dynamics(session, days)
    retention = await get_retention_metrics(session, days)

    expiring_soon = (
        await session.scalar(
            select(func.count())
            .select_from(Key)
            .where(Key.expiry_time > now_ms)
            .where(Key.expiry_time <= now_ms + 7 * 86400 * 1000)
        )
    ) or 0

    tariff_rows = (
        await session.execute(
            select(Tariff.name, func.count().label("cnt"))
            .select_from(Key)
            .join(Tariff, Key.tariff_id == Tariff.id, isouter=True)
            .where(Key.expiry_time > now_ms)
            .group_by(Tariff.name)
            .order_by(func.count().desc())
            .limit(8)
        )
    ).all()
    server_rows = (
        await session.execute(
            select(Key.server_id, func.count().label("cnt"))
            .where(Key.expiry_time > now_ms)
            .group_by(Key.server_id)
            .order_by(func.count().desc())
            .limit(8)
        )
    ).all()

    return {
        "days": days,
        "totals": {
            "views": int(totals_row.views or 0) if totals_row else 0,
            "visitors": int(totals_row.visitors or 0) if totals_row else 0,
            "viewsWeb": src_split["web"]["views"],
            "viewsWebapp": src_split["webapp"]["views"],
            "viewsPwa": src_split["pwa"]["views"],
            "visitorsWeb": src_split["web"]["visitors"],
            "visitorsWebapp": src_split["webapp"]["visitors"],
            "visitorsPwa": src_split["pwa"]["visitors"],
            "registrations": int(registrations),
            "registrationsTg": int(registrations_tg),
            "registrationsWeb": int(registrations_web),
            "checkoutVisitors": int(checkout_visitors),
            "payments": int(payments_row.cnt or 0) if payments_row else 0,
            "payers": int(payments_row.payers or 0) if payments_row else 0,
            "revenueRub": float(payments_row.revenue or 0) if payments_row else 0.0,
            "totalPayments": int(all_payments_row.cnt or 0) if all_payments_row else 0,
            "totalRevenueRub": float(all_payments_row.revenue or 0) if all_payments_row else 0.0,
            "activeKeys": int(active_keys),
            "botUsers": int(bot_users_total),
            "allPayers": int(all_payers),
            "newBuyers": int(new_buyers),
            "arpuRub": (total_revenue / all_payers) if all_payers else 0.0,
            "couponsUsed": int(coupons_used),
            "giftsActivated": int(gifts_used),
            "referrals": int(referrals_cnt),
            "expiringSoon": int(expiring_soon),
        },
        "daily": [
            {
                "date": row.day.strftime("%Y-%m-%d"),
                "views": int(row.views),
                "visitors": int(row.visitors),
            }
            for row in daily_rows
        ],
        "dailyWeb": [{"date": d, "views": v["views"], "visitors": v["visitors"]} for d, v in sorted(daily_web.items())],
        "dailyWebapp": [
            {"date": d, "views": v["views"], "visitors": v["visitors"]} for d, v in sorted(daily_webapp.items())
        ],
        "dailyPwa": [{"date": d, "views": v["views"], "visitors": v["visitors"]} for d, v in sorted(daily_pwa.items())],
        "dailyRegistrations": [{"date": row.day.strftime("%Y-%m-%d"), "count": int(row.cnt)} for row in daily_reg_rows],
        "dailyPayments": [
            {
                "date": row.day.strftime("%Y-%m-%d"),
                "payments": int(row.cnt),
                "revenueRub": float(row.revenue or 0),
                "sitePayments": int(row.site_cnt or 0),
                "siteRevenueRub": float(row.site_revenue or 0),
            }
            for row in daily_pay_rows
        ],
        "topPages": [
            {"slug": row.page_slug, "views": int(row.views), "visitors": int(row.visitors)} for row in top_pages
        ],
        "referrers": [{"source": row.referrer, "visitors": int(row.visitors)} for row in referrers],
        "devices": [{"device": row.device or "unknown", "visitors": int(row.visitors)} for row in devices],
        "abVariants": [
            {
                "variant": row.ab_variant,
                "views": int(row.views),
                "visitors": int(row.visitors),
                "checkoutVisitors": int(ab_checkout.get(row.ab_variant, 0) or 0),
            }
            for row in ab_rows
        ],
        "dailyBotUsers": [{"date": r.day.strftime("%Y-%m-%d"), "count": int(r.cnt)} for r in daily_bot_rows],
        "botSources": [
            {"source": (src_name_map.get(r.source_code) or r.source_code or "Прямой"), "users": int(r.cnt)}
            for r in bot_source_rows
        ],
        "paymentMethods": [
            {"method": r.method or "unknown", "payments": int(r.cnt), "revenueRub": float(r.rev or 0)}
            for r in method_rows
        ],
        "dailySubs": [
            {"date": e["date"], "created": e["created"], "expired": e["expired"]} for e in sub_dynamics["dailyEvents"]
        ],
        "activeTrend": sub_dynamics["activeTrend"],
        "retention": retention,
        "funnel": [
            {"key": "visitors", "value": int(totals_row.visitors or 0) if totals_row else 0},
            {"key": "login", "value": int(login_visitors)},
            {"key": "checkout", "value": int(checkout_visitors)},
            {"key": "paid", "value": int(payments_row.payers or 0) if payments_row else 0},
        ],
        "errors": {
            "unresolved": int(errors_unresolved),
            "newInPeriod": int(errors_new),
            "top": [
                {
                    "name": r[0] or "Error",
                    "message": (r[1] or "")[:120],
                    "count": int(r[2] or 0),
                    "lastSeen": r[3].isoformat() if r[3] else "",
                }
                for r in top_errors_rows
            ],
        },
        "tariffs": [{"tariff": r.name or "Без тарифа", "count": int(r.cnt)} for r in tariff_rows],
        "servers": [{"server": r.server_id or "—", "count": int(r.cnt)} for r in server_rows],
    }


def _error_signature(name: str, message: str, stack: str | None, url: str | None) -> str:
    """Группировочная подпись: name + первая stack-frame + pathname."""
    first_frame = ""
    if stack:
        for line in stack.split("\n"):
            s = line.strip()
            if s.startswith("at ") or "webpack-internal" in s or ".tsx:" in s or ".ts:" in s or ".js:" in s:
                first_frame = s[:200]
                break
    pathname = ""
    if url:
        try:
            from urllib.parse import urlparse

            pathname = urlparse(url).path[:100]
        except ValueError:
            pathname = ""
    key = f"{name}|{first_frame}|{pathname}|{message[:120]}"
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]


def _sanitize_http_url(value: str | None) -> str | None:
    if not value:
        return None
    trimmed = str(value).strip()
    if not trimmed:
        return None
    lowered = trimmed.lower()
    if not (lowered.startswith(("http://", "https://", "/"))):
        return None
    return trimmed[:500]


class ErrorReportIngest(BaseModel):
    name: str = ""
    message: str
    stack: str | None = None
    url: str | None = None
    user_agent: str | None = Field(default=None, alias="userAgent")
    tag: str | None = None
    context: dict | None = None


_ERROR_ALERT_THRESHOLDS = frozenset({10, 50, 200, 1000})
_NEW_ERROR_ALERTS_PER_HOUR = 6


async def _alert_web_error(name: str, message: str, url: str | None, count: int, is_new: bool) -> None:
    """Уведомляет администраторов о новой ошибке сайта или росте числа повторов."""
    try:
        if is_new:
            try:
                from core.rate_limit import check_and_increment
                from core.redis_cache import cache_incr_checked

                fired, redis_ok = await cache_incr_checked("web_err_new_alert:hour", 3600)
                if not redis_ok:
                    fired = check_and_increment("web_err_new_alert:hour", _NEW_ERROR_ALERTS_PER_HOUR, 3600)
                if fired > _NEW_ERROR_ALERTS_PER_HOUR:
                    return
            except Exception as exc:
                logger.debug("[Site] Не удалось проверить частоту оповещений ({})", type(exc).__name__)

        head = "🆕 Новая ошибка сайта" if is_new else f"📈 Всплеск ошибки сайта (×{count})"
        parts = [head, f"{(name or 'Error')[:120]}: {(message or '')[:300]}"]
        if url:
            parts.append(f"URL: {url[:200]}")
        if not is_new:
            parts.append(f"Всего повторов: {count}")
        parts.append("Подробнее — в админ-панели → Логи и здоровье → ошибки.")
        from services.admin_alert import send_admin_alert

        await send_admin_alert("\n".join(parts))
    except Exception as exc:
        logger.warning("[Site:Errors] Не удалось отправить админу уведомление об ошибке сайта: {}", exc)


@router.post("/api/web/error-reports")
@router.post("/error-reports")
async def ingest_error_report(
    body: ErrorReportIngest,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    try:
        from api.v2.routes.auth._common import _client_ip
        from core.rate_limit import check_and_increment
        from core.redis_cache import cache_incr_checked

        ip = _client_ip(request) or "unknown"
        count, redis_ok = await cache_incr_checked(f"error_report_rate:{ip}", 60)
        if not redis_ok:
            count = check_and_increment(f"error_report_rate:{ip}", 30, 60)
        if count > 30:
            raise HTTPException(status_code=429, detail="Too many error reports")
    except HTTPException:
        raise
    except Exception as exc:
        logger.debug("[Site] Не удалось проверить частоту отчётов об ошибках ({})", type(exc).__name__)

    server_identity = await _identity_from_cookie(session, request)
    server_identity_id = getattr(server_identity, "id", None) if server_identity else None

    safe_context = None
    if isinstance(body.context, dict):
        safe_context = _redact_sensitive(body.context)

    safe_url = _sanitize_http_url(body.url)

    signature = _error_signature(body.name, body.message, body.stack, safe_url)

    existing = (
        await session.execute(select(WebErrorReport).where(WebErrorReport.signature == signature))
    ).scalar_one_or_none()

    if existing:
        existing.count += 1
        existing.last_seen_at = datetime.now(timezone.utc)
        existing.resolved = False
        if safe_context is not None:
            existing.last_context = safe_context
        if server_identity_id:
            existing.last_identity_id = server_identity_id[:36]
        if existing.count in _ERROR_ALERT_THRESHOLDS:
            await _alert_web_error(
                existing.error_name, existing.error_message, existing.url, existing.count, is_new=False
            )
        return {"ok": True, "id": existing.id, "count": existing.count, "deduplicated": True}

    try:
        from api.v2.routes.auth._common import _client_ip
        from core.rate_limit import check_and_increment as _sig_check
        from core.redis_cache import cache_incr_checked as _sig_cache

        ip = _client_ip(request) or "unknown"
        unique_key = f"error_sig_unique:{ip}"
        count_uniq, redis_ok = await _sig_cache(unique_key, 3600)
        if not redis_ok:
            count_uniq = _sig_check(unique_key, 20, 3600)
        if count_uniq > 20:
            raise HTTPException(status_code=429, detail="Too many distinct errors")
    except HTTPException:
        raise
    except Exception as exc:
        logger.debug("[Site] Не удалось проверить число уникальных ошибок ({})", type(exc).__name__)

    report = WebErrorReport(
        id=str(uuid.uuid4()),
        signature=signature,
        error_name=body.name[:255] if body.name else "",
        error_message=body.message[:4000] if body.message else "",
        stack=body.stack[:16000] if body.stack else None,
        url=safe_url,
        user_agent=body.user_agent[:500] if body.user_agent else None,
        tag=body.tag[:64] if body.tag else None,
        last_identity_id=server_identity_id[:36] if server_identity_id else None,
        last_context=safe_context,
        count=1,
        resolved=False,
    )
    session.add(report)
    await _alert_web_error(report.error_name, report.error_message, report.url, 1, is_new=True)
    return {"ok": True, "id": report.id, "count": 1, "deduplicated": False}


@router.get("/api/web/error-reports")
@router.get("/error-reports")
async def list_error_reports(
    session: AsyncSession = Depends(get_session),
    _identity=Depends(verify_identity_designer),
    resolved: bool | None = Query(None),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    q = select(WebErrorReport).order_by(WebErrorReport.last_seen_at.desc())
    if resolved is not None:
        q = q.where(WebErrorReport.resolved == resolved)
    q = q.offset(offset).limit(limit)
    rows = (await session.execute(q)).scalars().all()
    return [
        {
            "id": r.id,
            "signature": r.signature,
            "errorName": r.error_name,
            "errorMessage": r.error_message,
            "stack": r.stack,
            "url": r.url,
            "userAgent": r.user_agent,
            "tag": r.tag,
            "lastIdentityId": r.last_identity_id,
            "lastContext": r.last_context,
            "count": r.count,
            "resolved": r.resolved,
            "firstSeenAt": r.first_seen_at.isoformat() if r.first_seen_at else None,
            "lastSeenAt": r.last_seen_at.isoformat() if r.last_seen_at else None,
        }
        for r in rows
    ]


class ErrorReportPatch(BaseModel):
    resolved: bool | None = None


@router.patch("/api/web/error-reports/{report_id}")
@router.patch("/error-reports/{report_id}")
async def update_error_report(
    report_id: str,
    body: ErrorReportPatch,
    session: AsyncSession = Depends(get_session),
    _identity=Depends(verify_identity_designer),
):
    report = await session.get(WebErrorReport, report_id)
    if not report:
        raise HTTPException(404, "Not found")
    if body.resolved is not None:
        report.resolved = body.resolved
    return {"ok": True, "resolved": report.resolved}


@router.delete("/api/web/error-reports/{report_id}")
@router.delete("/error-reports/{report_id}")
async def delete_error_report(
    report_id: str,
    session: AsyncSession = Depends(get_session),
    _identity=Depends(verify_identity_designer),
):
    report = await session.get(WebErrorReport, report_id)
    if not report:
        raise HTTPException(404, "Not found")
    await session.delete(report)
    return {"ok": True}


@router.post("/api/web/error-reports/resolve-all")
@router.post("/error-reports/resolve-all")
async def resolve_all_error_reports(
    session: AsyncSession = Depends(get_session),
    _identity=Depends(verify_identity_designer),
):
    from sqlalchemy import update as sa_update

    res = await session.execute(
        sa_update(WebErrorReport).where(WebErrorReport.resolved.is_(False)).values(resolved=True)
    )
    return {"ok": True, "updated": int(res.rowcount or 0)}


@router.delete("/api/web/error-reports")
@router.delete("/error-reports")
async def delete_error_reports_bulk(
    resolved: bool | None = Query(None),
    session: AsyncSession = Depends(get_session),
    _identity=Depends(verify_identity_designer),
):
    from sqlalchemy import delete as sa_delete

    stmt = sa_delete(WebErrorReport)
    if resolved is not None:
        stmt = stmt.where(WebErrorReport.resolved.is_(resolved))
    res = await session.execute(stmt)
    return {"ok": True, "deleted": int(res.rowcount or 0)}


@router.post("/api/web/install-default-design")
async def install_default_design(
    session: AsyncSession = Depends(get_session),
    _identity=Depends(verify_identity_designer),
):
    from database.web_default_seed import seed_default_site

    try:
        seeded = await seed_default_site(session, force=True)
        await session.flush()
    except Exception as e:
        logger.exception("[Site:Design] Установка оформления по умолчанию сорвалась: %s", e)
        raise HTTPException(status_code=500, detail=f"install_default_design: {type(e).__name__}: {e}") from e
    await bump_site_revision(session)
    await _audit_web_admin(session, _identity, "design.install_default", entity_type="site", entity_id="default")
    return {"ok": True, "seeded": seeded}


_SHOWCASE_SETTING_KEY = "web_showcase_mode"


@router.get("/api/web/showcase")
async def get_showcase_mode(
    session: AsyncSession = Depends(get_session),
    _identity=Depends(verify_identity_designer),
):
    """Состояние режима витрины: серверный флаг, действует в кабинетах администратора на любом устройстве."""
    from database.settings import get_setting

    return {"on": bool(await get_setting(session, _SHOWCASE_SETTING_KEY, False))}


@router.post("/api/web/showcase")
async def set_showcase_mode(
    payload: dict,
    session: AsyncSession = Depends(get_session),
    _identity=Depends(verify_identity_designer),
):
    """Включает или выключает режим витрины для кабинетов администратора."""
    from database.settings import set_setting

    on = bool((payload or {}).get("on"))
    await set_setting(session, _SHOWCASE_SETTING_KEY, on, description="Режим витрины кабинета для администратора")
    await _audit_web_admin(session, _identity, "design.showcase", entity_type="site", entity_id="showcase")
    return {"ok": True, "on": on}


_PACK_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")


_BUILTIN_PACK_IDS = {"core", "default"}
_PACK_BG_TASKS: set = set()

_BUILTIN_DESIGN_PACK_IDS = ()


def _installed_design_pack(pack: str) -> bool:
    """Сверяет прежнее имя с манифестом и файлами действующей установки."""
    from services.web import packs as web_packs

    try:
        directory = web_packs.PACKS_DIR.resolve()
        with web_packs._pack_lock(directory, shared=True):
            root = directory / pack
            path = root / web_packs.MANIFEST_NAME
            if root.is_symlink() or path.is_symlink() or not path.is_file():
                return False
            manifest = web_packs.read_manifest(path)
            if not manifest or manifest.get("id") != pack:
                return False
            entry = str(manifest.get("entry") or "").strip()
            seed = str(manifest.get("seed") or "").strip()
            if not entry and not seed:
                return False
            if not seed and (root / "seed.json").is_symlink():
                return False
            for name in (entry, seed):
                if not name:
                    continue
                file = root / name.lstrip("/")
                if file.resolve(strict=True) != file or not file.is_file():
                    return False
            return True
    except (OSError, RuntimeError, ValueError):
        return False


async def _valid_design_pack_id(pack: str) -> bool:
    """Для новых имён оставляет строгий формат, для старых требует установленный набор."""
    from services.web.navigation import _OBJECT_KEYS
    from services.web.packs import is_safe_pack_id

    if pack in _OBJECT_KEYS or pack == "prototype":
        return False
    if _PACK_ID_RE.fullmatch(pack):
        return True
    if pack != pack.strip() or not is_safe_pack_id(pack) or pack.casefold() in _BUILTIN_PACK_IDS:
        return False
    return await run_io(_installed_design_pack, pack)


@router.get("/api/web/packs/available", dependencies=[Depends(verify_identity_designer)])
async def list_available_packs_route(session: Annotated[AsyncSession, Depends(get_session)], fresh: bool = False):
    """Возвращает доступные наборы и их версии."""
    import asyncio

    from core.rpc import (
        entitled_packs_are_fresh,
        get_entitled_pack_meta,
        get_entitled_packs,
        refresh_entitled_packs,
    )
    from services.web.pack_releases import mark_previous_releases
    from services.web.packs import (
        available_pack_version,
        installed_pack_version,
        is_newer_version,
        packs_dir,
        previous_pack_version,
        read_manifest,
    )

    if fresh:
        await refresh_entitled_packs(force=True)
    elif not entitled_packs_are_fresh():
        try:
            task = asyncio.create_task(refresh_entitled_packs())
            _PACK_BG_TASKS.add(task)
            task.add_done_callback(_PACK_BG_TASKS.discard)
        except RuntimeError:
            pass
    entitled = get_entitled_packs()
    meta = get_entitled_pack_meta()

    packs = []
    for pack_id in entitled:
        if pack_id in _BUILTIN_PACK_IDS:
            continue
        info = meta.get(pack_id) or {}
        available_version = str(info.get("version") or "").strip()
        local_version = installed_pack_version(pack_id)
        packs.append({
            "id": pack_id,
            "name": str(info.get("name") or pack_id),
            "description": str(info.get("description") or ""),
            "installed": bool(local_version),
            "installedVersion": local_version,
            "previousVersion": await run_io(previous_pack_version, pack_id) if local_version else "",
            "version": available_version,
            "updateAvailable": bool(
                local_version and available_version and is_newer_version(available_version, local_version)
            ),
            "builtin": False,
        })

    default_info = meta.get("default") or {}
    default_manifest = read_manifest(packs_dir() / "default" / "manifest.json") or {}
    default_version = str(default_info.get("version") or "").strip()
    if not default_version:
        default_version = await available_pack_version("default")
    default_local_version = installed_pack_version("default")
    packs.append({
        "id": "default",
        "name": str(default_info.get("name") or default_manifest.get("name") or "Стандарт"),
        "description": str(default_info.get("description") or "Встроенный набор"),
        "installed": bool(default_local_version),
        "installedVersion": default_local_version,
        "previousVersion": await run_io(previous_pack_version, "default") if default_local_version else "",
        "version": default_version,
        "updateAvailable": bool(
            default_local_version and default_version and is_newer_version(default_version, default_local_version)
        ),
        "builtin": True,
    })
    packs.sort(key=lambda pack: str(pack.get("name") or pack["id"]).lower())
    await mark_previous_releases(session, packs)
    return {"packs": packs, "packCheckVersion": 1, "packReleaseVersion": 1}


async def _check_pack_access(pack_id: str) -> None:
    from core.rpc import refresh_entitled_packs

    if not pack_id:
        raise HTTPException(status_code=400, detail="Не указан набор")
    if pack_id != "default" and pack_id not in await refresh_entitled_packs():
        raise HTTPException(status_code=403, detail="Доступ к набору не выдан")


@router.post("/api/web/packs/check", dependencies=[Depends(verify_identity_designer)])
async def check_pack_route(payload: dict, session: Annotated[AsyncSession, Depends(get_session)]):
    """Проверяет доступную сборку и использование исчезающих блоков без установки."""
    from database.web_default_seed import pack_block_usage
    from services.web.packs import download_and_check_pack, is_safe_pack_id

    pack_id = str(payload.get("pack_id") or "").strip()
    if not is_safe_pack_id(pack_id):
        raise HTTPException(status_code=400, detail="Некорректный идентификатор набора")
    await _check_pack_access(pack_id)
    if "release" in payload:
        from services.web.pack_releases import check_release
        from services.web.packs import PackRevisionConflictError

        mode = payload["release"]
        version = payload.get("version")
        if mode not in ("update", "restore") or (mode == "restore" and (not isinstance(version, str) or not version)):
            raise HTTPException(status_code=400, detail="Некорректный запрос проверки версии набора")
        try:
            report = await check_release(session, pack_id, restoring=mode == "restore", version=version or "")
        except (PackRevisionConflictError, ValueError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
    else:
        report = await download_and_check_pack(pack_id)
    if report is None:
        raise HTTPException(status_code=502, detail="Не удалось получить проверенный архив набора.")
    report["packStateVersion"] = 1
    if "release" not in payload and report["removedTypes"]:
        usage = await pack_block_usage(session, report["removedTypes"])
        report["usage"] = usage
        if usage["blocks"]:
            report["ok"] = False
            report["issues"].append({
                "code": "blocks_in_use",
                "message": "Обновление убирает типы блоков, которые используются на страницах сайта.",
            })
    return report


@router.post("/api/web/packs/install", dependencies=[Depends(verify_identity_designer)])
async def install_pack_route(payload: dict):
    """Устанавливает или обновляет доступный набор."""
    from services.web.packs import PackRevisionConflictError, download_and_install_pack

    pack_id = str(payload.get("pack_id") or "").strip()
    await _check_pack_access(pack_id)
    digest = payload.get("sha256")
    if "sha256" in payload and (not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)):
        raise HTTPException(status_code=400, detail="Некорректная контрольная сумма набора")
    try:
        result = await download_and_install_pack(
            pack_id, prepare=payload.get("prepare") is True, expected_sha256=digest
        )
    except PackRevisionConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not result.ok:
        raise HTTPException(status_code=400, detail=result.error or "Не удалось установить набор")
    response = {"ok": True, "pack_id": result.pack_id, "version": result.version}
    if result.token:
        response.update(token=result.token, manifest=result.manifest)
    return response


@router.post("/api/web/packs/rollback", dependencies=[Depends(verify_identity_designer)])
async def prepare_pack_rollback_route(payload: dict):
    """Готовит к проверке предыдущую локальную версию набора."""
    from services.web.packs import discard_prepared_pack, prepare_previous_pack

    pack_id = str(payload.get("pack_id") or "").strip()
    await _check_pack_access(pack_id)
    result = await run_io(prepare_previous_pack, pack_id)
    if not result.ok:
        raise HTTPException(status_code=409, detail=result.error or "Нет предыдущей версии набора")
    if payload.get("version") and result.version != payload["version"]:
        await run_io(discard_prepared_pack, pack_id, result.token)
        raise HTTPException(status_code=409, detail="Версия для отката изменилась. Обновите список наборов.")
    return {
        "ok": True,
        "pack_id": pack_id,
        "version": result.version,
        "token": result.token,
        "manifest": result.manifest,
    }


@router.post("/api/web/packs/activate", dependencies=[Depends(verify_identity_designer)])
async def activate_pack_route(payload: dict, session: Annotated[AsyncSession, Depends(get_session)]):
    """Применяет проверенную вебом сборку, если она сохраняет используемые блоки."""
    from database.web_default_seed import pack_block_usage
    from services.web.packs import activate_prepared_pack, prepared_removed_types

    pack_id = str(payload.get("pack_id") or "").strip()
    token = str(payload.get("token") or "")
    await _check_pack_access(pack_id)
    if "release" in payload:
        raise HTTPException(status_code=400, detail="Для совместного отката используйте activate-release")
    removed = await run_io(prepared_removed_types, pack_id, token)
    if removed:
        usage = await pack_block_usage(session, removed)
        if usage["blocks"]:
            pages = ", ".join(usage["pages"])
            raise HTTPException(
                status_code=409,
                detail=f"Обновление убирает типы блоков ({', '.join(removed)}), которые используются на страницах {pages}.",
            )
    result = await run_io(activate_prepared_pack, pack_id, token)
    return _activation_response(result)


def _activation_response(result) -> dict:
    if not result.ok or not result.manifest:
        raise HTTPException(status_code=409, detail=result.error or "Не удалось применить сборку")
    return {
        "ok": True,
        "pack_id": result.pack_id,
        "version": result.version,
        "entry": result.manifest["entry"],
        "installRevision": result.manifest["installRevision"],
        "assetBase": result.manifest["assetBase"],
    }


@router.post("/api/web/packs/activate-release")
async def activate_pack_release_route(
    payload: dict,
    session: Annotated[AsyncSession, Depends(get_session)],
    identity: Annotated[object, Depends(verify_identity_designer)],
):
    """Фиксирует проверенную версию и точку возврата вместе с данными сайта."""
    from services.web.pack_releases import apply_release
    from services.web.packs import PackRevisionConflictError, is_safe_pack_id

    pack_id = str(payload.get("pack_id") or "").strip()
    token = payload.get("token")
    release = payload.get("release")
    mode = release.get("mode") if isinstance(release, dict) else None
    fingerprint = release.get("fingerprint") if isinstance(release, dict) else None
    if (
        not is_safe_pack_id(pack_id)
        or mode not in ("update", "restore")
        or not isinstance(token, str)
        or not re.fullmatch(r"[01][a-f0-9]{63}", token)
        or not isinstance(fingerprint, str)
        or not re.fullmatch(r"[a-f0-9]{64}", fingerprint)
    ):
        raise HTTPException(status_code=400, detail="Нужны подготовленная сборка и подтверждение проверки.")
    await _check_pack_access(pack_id)

    async def audit(metadata: dict) -> None:
        await _audit_web_admin(
            session, identity, f"pack.{mode}", entity_type="pack", entity_id=pack_id, metadata=metadata
        )

    try:
        result = await apply_release(
            session, pack_id, token, restoring=mode == "restore", fingerprint=fingerprint, audit=audit
        )
    except (PackRevisionConflictError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {**_activation_response(result), "release": {"mode": mode, "fingerprint": fingerprint}}


@router.post("/api/web/packs/discard", dependencies=[Depends(verify_identity_designer)])
async def discard_pack_route(payload: dict):
    """Снимает с проверки временную сборку."""
    from services.web.packs import discard_prepared_pack

    await run_io(discard_prepared_pack, str(payload.get("pack_id") or "").strip(), str(payload.get("token") or ""))
    return {"ok": True}


@router.post("/api/web/packs/uninstall")
async def uninstall_pack_route(
    payload: dict,
    session: AsyncSession = Depends(get_session),
    _identity=Depends(verify_identity_designer),
):
    """Удаляет установленный набор с подтверждением, если его блоки используются."""
    from database.models import WebPackRelease
    from database.web_default_seed import pack_block_usage
    from services.web.packs import PackRevisionConflictError, installed_pack_revision, list_installed_packs, remove_pack

    pack_id = str((payload or {}).get("pack_id") or "").strip()
    force = bool((payload or {}).get("force"))
    if pack_id in _BUILTIN_PACK_IDS:
        raise HTTPException(status_code=400, detail="Встроенный набор удалить нельзя")

    revision = installed_pack_revision(pack_id)
    if force and payload.get("revision") is not None and payload["revision"] != revision:
        raise HTTPException(status_code=409, detail="Набор изменился. Проверьте использование его блоков ещё раз.")
    manifest = next((m for m in list_installed_packs() if str(m.get("id") or "") == pack_id), None)
    usage = {"blocks": 0, "pages": []}
    if manifest is not None:
        types = [str(item.get("type") or "") for item in (manifest.get("elements") or []) if isinstance(item, dict)]
        usage = await pack_block_usage(session, types)
    if usage["blocks"] > 0 and not force:
        return {
            "ok": False,
            "pack_id": pack_id,
            "needsConfirm": True,
            "revision": revision,
            "usage": usage,
        }

    from database.web_domains import assigned_hosts

    if await assigned_hosts(session, pack_id):
        raise HTTPException(409, "Набор назначен сайту. Сначала смените оформление в настройках сайтов")

    await session.execute(delete(WebPackRelease).where(WebPackRelease.pack_id == pack_id))
    try:
        removed = await run_io(lambda: remove_pack(pack_id, expected_revision=revision))
    except PackRevisionConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not removed:
        raise HTTPException(status_code=404, detail="Набор не установлен")
    return {"ok": True, "pack_id": pack_id, "usage": usage}


@router.get("/api/web/packs/{pack}/settings")
async def get_pack_settings(
    pack: str,
    session: AsyncSession = Depends(get_session),
    _identity=Depends(verify_identity_designer),
):
    """Значения собственных настроек набора: живут в теме лендинга, поэтому уезжают вместе с дизайном."""
    if not await _valid_design_pack_id(pack):
        raise HTTPException(status_code=400, detail="Некорректный id набора")
    current, _ = await _resolve_variant(session, "landing", None)
    tokens = dict(current.theme_tokens or {})
    bucket = tokens.get("packSettings")
    values = bucket.get(pack) if isinstance(bucket, dict) and isinstance(bucket.get(pack), dict) else {}
    return {"pack": pack, "values": values}


_PACK_SETTINGS_MAX_KEYS = 64
_PACK_SETTINGS_MAX_VALUE_LEN = 2000
_PACK_SETTINGS_MAX_LIST_ITEMS = 100
_PACK_SETTINGS_MAX_LIST_BYTES = 128 * 1024


def _pack_list_key(key: str) -> bool:
    return (
        isinstance(key, str)
        and bool(re.fullmatch(r"[\w.-]{1,64}", key))
        and all(part not in {"", "__proto__", "constructor", "prototype"} for part in key.split("."))
    )


def _pack_list_value(value: object, depth: int = 0, lists: int = 0) -> bool:
    """Проверяет строки и два уровня списков, поддерживаемые редактором."""
    if isinstance(value, list):
        return (
            depth < 4
            and lists < 2
            and len(value) <= _PACK_SETTINGS_MAX_LIST_ITEMS
            and all(_pack_list_value(item, depth + 1, lists + 1) for item in value)
        )
    if isinstance(value, dict):
        return (
            depth < 4
            and len(value) <= _PACK_SETTINGS_MAX_KEYS
            and all(_pack_list_key(key) and _pack_list_value(item, depth + 1, lists) for key, item in value.items())
        )
    if isinstance(value, str):
        return len(value) <= _PACK_SETTINGS_MAX_VALUE_LEN and "\x00" not in value
    return value is None or isinstance(value, int | float | bool)


def _check_pack_list_size(values: dict[str, object]) -> None:
    """Ограничивает суммарный объём списков после слияния изменений."""
    import json

    lists = {key: value for key, value in values.items() if isinstance(value, list)}
    encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    size = 0
    try:
        for chunk in encoder.iterencode(lists):
            size += len(chunk.encode("utf-8"))
            if size > _PACK_SETTINGS_MAX_LIST_BYTES:
                raise HTTPException(status_code=400, detail="Списки настроек набора превышают 128 КиБ")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Некорректное значение в списке настроек") from exc


@router.post("/api/web/packs/{pack}/settings")
async def save_pack_settings(
    pack: str,
    payload: dict,
    session: AsyncSession = Depends(get_session),
    _identity=Depends(verify_identity_designer),
):
    """Сохраняет настройки набора в теме лендинга, включая списки при частичном обновлении."""
    if not await _valid_design_pack_id(pack):
        raise HTTPException(status_code=400, detail="Некорректный id набора")
    raw = (payload or {}).get("values")
    if not isinstance(raw, dict):
        raise HTTPException(status_code=400, detail="Нужен объект values")
    if len(raw) > _PACK_SETTINGS_MAX_KEYS:
        raise HTTPException(status_code=400, detail=f"Не больше {_PACK_SETTINGS_MAX_KEYS} настроек у набора")
    changed_keys = payload.get("changedKeys")
    if changed_keys is not None and (
        not isinstance(changed_keys, list)
        or len(changed_keys) > _PACK_SETTINGS_MAX_KEYS
        or any(not isinstance(key, str) or not key or len(key) > 64 for key in changed_keys)
    ):
        raise HTTPException(status_code=400, detail="Некорректный список изменённых настроек")
    values: dict[str, object] = {}
    for key, value in raw.items():
        if changed_keys is not None and key not in changed_keys:
            continue
        if changed_keys is not None and isinstance(value, list):
            if not _pack_list_key(key) or not _pack_list_value(value):
                raise HTTPException(status_code=400, detail="Некорректный список в настройках набора")
            values[key] = value
            continue
        if not isinstance(value, str | int | float | bool) and value is not None:
            if changed_keys is not None:
                raise HTTPException(status_code=400, detail=f"Недопустимый тип значения настройки «{key}»")
            continue
        if isinstance(value, str) and len(value) > _PACK_SETTINGS_MAX_VALUE_LEN:
            raise HTTPException(
                status_code=400,
                detail=f"Значение «{str(key)[:32]}» длиннее {_PACK_SETTINGS_MAX_VALUE_LEN} символов",
            )
        values[str(key)[:64]] = value
    current, _ = await _resolve_variant(session, "landing", None)
    await session.refresh(current, attribute_names=["theme_tokens"], with_for_update=True)
    tokens = dict(current.theme_tokens or {})
    bucket = dict(tokens.get("packSettings") or {}) if isinstance(tokens.get("packSettings"), dict) else {}
    if changed_keys is not None:
        merged = dict(bucket[pack]) if isinstance(bucket.get(pack), dict) else {}
        for key in changed_keys:
            if key in values:
                merged[key] = values[key]
            else:
                merged.pop(key, None)
        if len(merged) > _PACK_SETTINGS_MAX_KEYS:
            raise HTTPException(status_code=400, detail=f"Не больше {_PACK_SETTINGS_MAX_KEYS} настроек у набора")
        if any(isinstance(value, list) for value in values.values()):
            _check_pack_list_size(merged)
        values = merged
    bucket[pack] = values
    tokens["packSettings"] = bucket
    current.theme_tokens = tokens
    await session.flush()
    await bump_site_revision(session)
    await _audit_web_admin(session, _identity, "design.pack_settings", entity_type="pack", entity_id=pack)
    return {"ok": True, "pack": pack, "values": values, "variant_key": current.variant_key}


@router.get("/api/web/design/backups")
async def design_backups(session: AsyncSession = Depends(get_session), _identity=Depends(verify_identity_designer)):
    """Возвращает историю сохранённых конфигураций текущего сайта."""
    from database.web_design_backups import MANUAL_LIMIT, list_backups

    return {"items": await list_backups(session), "limit": MANUAL_LIMIT}


@router.post("/api/web/design/backups")
async def create_design_backup(
    session: AsyncSession = Depends(get_session), _identity=Depends(verify_identity_designer)
):
    """Создаёт ручную копию сайта."""
    from database.web_design_backups import create_backup

    try:
        backup_id = await create_backup(session)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    await _audit_web_admin(session, _identity, "design.backup", entity_type="design", entity_id=backup_id)
    return {"id": backup_id}


@router.post("/api/web/design/backups/{backup_id}/restore")
async def restore_design_backup(
    backup_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    _identity=Depends(verify_identity_designer),
):
    """Восстанавливает сайт и сохраняет возможность отменить действие."""
    from database.web_design_backups import restore_backup

    try:
        await restore_backup(session, str(backup_id))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Копия не найдена или уже заменена.") from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    await bump_site_revision(session, defer_cache=True)
    await _audit_web_admin(session, _identity, "design.restore", entity_type="design", entity_id=str(backup_id))
    return {"ok": True}


@router.get("/api/web/design/snapshot")
async def design_snapshot_state(
    session: AsyncSession = Depends(get_session),
    _identity=Depends(verify_identity_designer),
):
    """Есть ли снимок сайта, снятый перед установкой дизайна, и когда он снят."""
    from database.web_default_seed import load_site_snapshot

    payload = await load_site_snapshot(session)
    if not payload:
        return {"exists": False}
    site = payload.get("site") if isinstance(payload.get("site"), dict) else {}
    return {
        "exists": True,
        "takenAt": payload.get("taken_at"),
        "reason": payload.get("reason"),
        "pages": sum(1 for k, v in site.items() if not k.startswith("_") and isinstance(v, list)),
    }


@router.post("/api/web/design/rollback")
async def design_rollback(
    session: AsyncSession = Depends(get_session),
    _identity=Depends(verify_identity_designer),
):
    """Возвращает сайт к снимку, снятому перед последней установкой дизайна."""
    from database.web_default_seed import restore_site_snapshot

    restored = await restore_site_snapshot(session)
    if not restored:
        raise HTTPException(status_code=404, detail="Снимка сайта нет")
    await session.flush()
    await bump_site_revision(session)
    await _audit_web_admin(session, _identity, "design.rollback", entity_type="design", entity_id="snapshot")
    return {"ok": True}


@router.get("/api/web/packs/installed")
async def list_installed_packs_route():
    """Возвращает публичные манифесты установленных наборов."""
    from services.web.packs import list_installed_packs

    return {"packs": await run_io(lambda: list_installed_packs(include_revision=True))}


@router.get("/api/web/packs")
async def list_packs(
    session: AsyncSession = Depends(get_session),
    _identity=Depends(verify_identity_designer),
):
    """Список своих (не встроенных) сохранённых наборов + статус сохранения встроенных дизайн-паков."""
    from core.rpc import refresh_entitled_packs
    from database.web_default_seed import has_builtin_pack_file, list_custom_pack_designs, load_pack_design

    entitled = set(await refresh_entitled_packs())
    custom = await list_custom_pack_designs(session, _BUILTIN_PACK_IDS)
    builtin_saved: dict[str, bool] = {}
    for pid in _BUILTIN_DESIGN_PACK_IDS:
        builtin_saved[pid] = bool(await load_pack_design(session, pid)) or has_builtin_pack_file(pid) or pid in entitled
    return {"custom": custom, "builtinSaved": builtin_saved}


@router.get("/api/web/packs/{pack}/design")
async def get_pack_design_status(
    pack: str,
    session: AsyncSession = Depends(get_session),
    _identity=Depends(verify_identity_designer),
):
    """Сохранён ли дизайн набора (для состояния кнопки «Установить»)."""
    if not await _valid_design_pack_id(pack):
        raise HTTPException(status_code=400, detail="Некорректный id набора")
    if pack == "default":
        return {"pack": pack, "saved": True, "builtin": True}
    from database.web_default_seed import load_pack_design

    site = await load_pack_design(session, pack)
    return {"pack": pack, "saved": bool(site), "builtin": pack in _BUILTIN_PACK_IDS}


@router.post("/api/web/packs")
async def create_custom_pack(
    request: Request,
    session: AsyncSession = Depends(get_session),
    _identity=Depends(verify_identity_designer),
):
    """Создаёт новый свой набор из текущего сайта (захват) с заданным именем."""
    from uuid import uuid4

    from database.web_default_seed import capture_and_store_pack_design

    try:
        body = await request.json()
    except Exception:
        body = {}
    name = str((body or {}).get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Укажите название набора")
    description = str((body or {}).get("description") or "").strip()
    pack_id = "c" + uuid4().hex[:20]
    try:
        await capture_and_store_pack_design(session, pack_id, name=name, description=description)
        await session.flush()
    except Exception as e:
        logger.exception("[Site:Packs] Создание своего набора сорвалось: %s", e)
        raise HTTPException(status_code=500, detail=f"create_custom_pack: {type(e).__name__}: {e}") from e
    await _audit_web_admin(session, _identity, "design.create_pack", entity_type="pack", entity_id=pack_id)
    return {"ok": True, "id": pack_id, "name": name}


@router.post("/api/web/packs/{pack}/capture")
async def capture_pack_design(
    pack: str,
    session: AsyncSession = Depends(get_session),
    _identity=Depends(verify_identity_designer),
):
    """Снимает текущий сайт и сохраняет как дизайн существующего набора (встроенного дизайн-пака)."""
    if pack in _BUILTIN_PACK_IDS or not await _valid_design_pack_id(pack):
        raise HTTPException(status_code=400, detail="Нельзя сохранять для этого набора")
    from database.web_default_seed import capture_and_store_pack_design

    try:
        site = await capture_and_store_pack_design(session, pack)
        await session.flush()
    except Exception as e:
        logger.exception("[Site:Packs] Снимок оформления набора не сделан: %s", e)
        raise HTTPException(status_code=500, detail=f"capture_pack_design: {type(e).__name__}: {e}") from e
    await _audit_web_admin(session, _identity, "design.capture_pack", entity_type="pack", entity_id=pack)
    pages_count = sum(1 for k, v in site.items() if not k.startswith("_") and isinstance(v, list))
    return {"ok": True, "pack": pack, "pages": pages_count}


@router.post("/api/web/blocks-pack/import")
async def import_blocks_pack(
    request: Request,
    session: AsyncSession = Depends(get_session),
    _identity=Depends(verify_identity_designer),
):
    """Добавляет блоки из файла набора в глобальную тему конструктора."""
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Некорректный файл набора (ожидается JSON)") from None
    if isinstance(body, list):
        blueprints = body
    elif isinstance(body, dict):
        blueprints = body.get("blueprints")
    else:
        blueprints = None
    if not isinstance(blueprints, list) or not blueprints:
        raise HTTPException(status_code=400, detail="Файл набора не содержит блоков (blueprints)")
    valid = [
        b
        for b in blueprints
        if isinstance(b, dict) and str(b.get("slug") or "").strip() and str(b.get("runtime") or "").strip()
    ]
    if not valid:
        raise HTTPException(status_code=400, detail="Некорректный формат блоков в файле набора")
    current, _ = await _resolve_variant(session, "landing", None)
    tokens = dict(current.theme_tokens or {})
    existing = tokens.get("customElementBlueprints")
    existing = existing if isinstance(existing, list) else []
    by_slug: dict = {}
    for b in existing:
        if isinstance(b, dict) and b.get("slug"):
            by_slug[str(b["slug"])] = b
    added = 0
    for b in valid:
        slug = str(b["slug"]).strip()
        previous = by_slug.get(slug)
        if previous is None:
            added += 1
        else:
            replacement = dict(b)
            replacement["id"] = str(previous.get("id") or "").strip() or slug
            b = replacement
        by_slug[slug] = b
    tokens["customElementBlueprints"] = list(by_slug.values())
    cleaned_tokens, _replaced = migrate_json_data_uris(tokens)
    current.theme_tokens = cleaned_tokens
    await session.flush()
    await bump_site_revision(session)
    await _audit_web_admin(session, _identity, "blocks.import_pack", entity_type="site", entity_id="blueprints")
    return {"ok": True, "added": added, "total": len(by_slug)}


async def _merge_blueprints_into_landing(session: AsyncSession, blueprints: list) -> tuple[int, int]:
    valid = [
        b
        for b in blueprints
        if isinstance(b, dict) and str(b.get("slug") or "").strip() and str(b.get("runtime") or "").strip()
    ]
    current, _ = await _resolve_variant(session, "landing", None)
    tokens = dict(current.theme_tokens or {})
    existing = tokens.get("customElementBlueprints")
    existing = existing if isinstance(existing, list) else []
    by_slug: dict = {}
    for b in existing:
        if isinstance(b, dict) and b.get("slug"):
            by_slug[str(b["slug"]).strip()] = b
    added = 0
    for b in valid:
        slug = str(b["slug"]).strip()
        b = {**b, "slug": slug}
        previous = by_slug.get(slug)
        if previous is None:
            added += 1
        else:
            b["id"] = str(previous.get("id") or "").strip() or slug
        by_slug[slug] = b
    tokens["customElementBlueprints"] = list(by_slug.values())
    cleaned_tokens, _replaced = migrate_json_data_uris(tokens)
    current.theme_tokens = cleaned_tokens
    await session.flush()
    return added, len(by_slug)


async def _merge_wiring_into_landing(session: AsyncSession, wiring: dict) -> tuple[int, int]:
    """Добавляет экраны набора, сохраняя шапку и подвал сайта."""
    screens = wiring.get("screens")
    screens = (
        [s for s in screens if isinstance(s, dict) and str(s.get("id") or "").strip()]
        if isinstance(screens, list)
        else []
    )
    current, _ = await _resolve_variant(session, "landing", None)
    tokens = dict(current.theme_tokens or {})
    stored = tokens.get("customPackWiring")
    stored = stored if isinstance(stored, dict) else {}

    by_id: dict = {}
    for item in stored.get("screens") if isinstance(stored.get("screens"), list) else []:
        if isinstance(item, dict) and str(item.get("id") or "").strip():
            by_id[str(item["id"]).strip()] = item
    added = 0
    for item in screens:
        key = str(item["id"]).strip()
        if key not in by_id:
            added += 1
        by_id[key] = item

    slots = stored.get("chrome") if isinstance(stored.get("chrome"), dict) else {}
    next_chrome = {"header": str(slots.get("header") or ""), "footer": str(slots.get("footer") or "")}

    tokens["customPackWiring"] = {"screens": list(by_id.values()), "chrome": next_chrome}
    current.theme_tokens = tokens
    await session.flush()
    return added, 0


def _reject_supplied_pack_blocks(design: dict) -> None:
    """Набор, поставляемый с сайтом, не передаётся: его блоки не уезжают ни в файл, ни в чужой дизайн."""
    from services.web.packs import installed_pack_block_types

    used: set[str] = set()
    for slug, blocks in design.items():
        if str(slug).startswith("_") or not isinstance(blocks, list):
            continue
        for block in blocks:
            if isinstance(block, dict):
                kind = str(block.get("type") or "").strip()
                if kind:
                    used.add(kind)
    themes = [design.get("_theme"), design.get("_global_theme")]
    page_themes = design.get("_page_themes")
    if isinstance(page_themes, dict):
        themes.extend(page_themes.values())
    referenced: set[str] = set()
    for tokens in themes:
        if not isinstance(tokens, dict):
            continue
        chrome = str(tokens.get("chromePack") or "").strip()
        if chrome:
            referenced.add(chrome)
        bucket = tokens.get("packSettings")
        if isinstance(bucket, dict):
            referenced.update(str(key).strip() for key in bucket if str(key).strip())

    if not used and not referenced:
        return
    blocked = [
        info["name"]
        for pack_id, info in installed_pack_block_types().items()
        if pack_id in referenced or any(kind in used for kind in info["types"])
    ]
    if blocked:
        names = ", ".join(f"«{name}»" for name in sorted(blocked))
        raise HTTPException(
            status_code=409,
            detail=(
                f"Сайт держится на наборе {names}, который поставляется с сайтом. "
                "Такой набор передавать нельзя: уберите его блоки и оформление со страниц "
                "или соберите набор из своих элементов в мастерской."
            ),
        )


def _pack_download_header(name: str) -> str:
    """Сохраняет Unicode в имени архива при передаче заголовка через HTTP."""
    from urllib.parse import quote

    stem = "".join(c for c in name if c.isalnum() or c in "-_") or "pack"
    if stem.isascii():
        return f'attachment; filename="{stem}.solopack.zip"'
    return f"""attachment; filename="pack.solopack.zip"; filename*=UTF-8''{quote(stem)}.solopack.zip"""


@router.get("/api/web/packs/export-current.zip")
async def export_current_as_pack_zip(
    name: str = Query(default="Набор"),
    session: AsyncSession = Depends(get_session),
    _identity=Depends(verify_identity_designer),
):
    """Собирает текущий сайт в zip-набор: blocks.json (блоки) + design.json (установка дизайна) + meta.json."""
    import io
    import json as _json
    import zipfile

    from fastapi.responses import Response

    from database.web_default_seed import capture_current_site

    design = await capture_current_site(session, active=True)
    _reject_supplied_pack_blocks(design)
    tokens = design.get("_page_themes", {}).get("landing", {})
    blueprints = tokens.get("customElementBlueprints")
    blueprints = blueprints if isinstance(blueprints, list) else []
    safe_name = str(name or "Набор")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "meta.json",
            _json.dumps({"name": safe_name, "version": 1, "kind": "solo-pack"}, ensure_ascii=False, indent=2),
        )
        zf.writestr("blocks.json", _json.dumps({"blueprints": blueprints}, ensure_ascii=False, indent=2))
        zf.writestr("design.json", _json.dumps(design, ensure_ascii=False, indent=2))
        stored_wiring = tokens.get("customPackWiring")
        if isinstance(stored_wiring, dict) and stored_wiring:
            zf.writestr("wiring.json", _json.dumps(stored_wiring, ensure_ascii=False, indent=2))
    buf.seek(0)
    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": _pack_download_header(safe_name)},
    )


@router.get("/api/web/packs/export-elements.zip")
async def export_elements_as_pack_zip(
    name: str = Query(default="Набор"),
    description: str = Query(default=""),
    slugs: str = Query(default=""),
    session: AsyncSession = Depends(get_session),
    _identity=Depends(verify_identity_designer),
):
    """Собирает выбранные свои элементы в zip-набор для передачи другому админу: meta.json + blocks.json."""
    import io
    import json as _json
    import zipfile

    from fastapi.responses import Response

    current, _ = await _resolve_variant(session, "landing", None)
    tokens = dict(current.theme_tokens or {})
    stored = tokens.get("customElementBlueprints")
    stored = stored if isinstance(stored, list) else []

    wanted = {part.strip() for part in str(slugs or "").split(",") if part.strip()}
    blueprints = [
        item
        for item in stored
        if isinstance(item, dict) and (not wanted or str(item.get("slug") or "").strip() in wanted)
    ]
    if not blueprints:
        raise HTTPException(status_code=400, detail="Нет элементов для набора")

    safe_name = str(name or "Набор").strip() or "Набор"
    meta = {
        "name": safe_name,
        "description": str(description or "").strip(),
        "version": 1,
        "kind": "solo-pack",
        "elements": len(blueprints),
    }
    taken = {str(item.get("slug") or "").strip() for item in blueprints}
    stored = tokens.get("customPackWiring")
    stored = stored if isinstance(stored, dict) else {}
    screens = [s for s in (stored.get("screens") or []) if isinstance(s, dict)]
    slots = stored.get("chrome") if isinstance(stored.get("chrome"), dict) else {}
    wiring = {
        "screens": screens,
        "chrome": {
            slot: str(slots.get(slot) or "") for slot in ("header", "footer") if str(slots.get(slot) or "") in taken
        },
    }

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("meta.json", _json.dumps(meta, ensure_ascii=False, indent=2))
        zf.writestr("blocks.json", _json.dumps({"blueprints": blueprints}, ensure_ascii=False, indent=2))
        if wiring["screens"] or wiring["chrome"]:
            zf.writestr("wiring.json", _json.dumps(wiring, ensure_ascii=False, indent=2))
    buf.seek(0)
    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": _pack_download_header(safe_name)},
    )


@router.post("/api/web/packs/inspect-zip", dependencies=[Depends(verify_identity_designer)])
async def inspect_pack_zip(session: Annotated[AsyncSession, Depends(get_session)], file: Annotated[UploadFile, File()]):
    """Проверяет формат архива и будущие замены без установки."""
    from api.shared.pack_exchange import exchange_impact, inspect_upload

    pack = await run_io(inspect_upload, file)
    impact = None
    if pack.report["ok"] and pack.report["kind"] == "constructor":
        impact = await exchange_impact(session, pack)
    return {**pack.report, "impact": impact}


@router.post("/api/web/packs/import-zip")
async def import_pack_zip(
    file: Annotated[UploadFile, File()],
    session: Annotated[AsyncSession, Depends(get_session)],
    _identity: Annotated[object, Depends(verify_identity_designer)],
    fingerprint: Annotated[str | None, Form()] = None,
    revision: Annotated[str | None, Form()] = None,
):
    """Импортирует элементы и сохраняет дизайн конструктора после проверки архива."""
    from uuid import uuid4

    from api.shared.pack_exchange import exchange_impact, inspect_upload
    from database.web_default_seed import store_pack_design

    checked = fingerprint is not None or revision is not None
    if checked and not all(re.fullmatch(r"[a-f0-9]{64}", value or "") for value in (fingerprint, revision)):
        raise HTTPException(400, "Для подтверждения нужны контрольная сумма и ревизия проверки")
    pack = await run_io(inspect_upload, file)
    report = pack.report
    if checked and report["fingerprint"] != fingerprint:
        raise HTTPException(409, "Файл изменился. Проверьте архив ещё раз.")
    if not report["ok"]:
        raise HTTPException(400, report["issues"][0]["message"])
    if report["kind"] == "catalog":
        raise HTTPException(400, "Это набор из каталога. Откройте «Наборы» → «Каталог» и установите его оттуда.")
    if checked:
        impact = await exchange_impact(session, pack, lock=True)
        if impact["revision"] != revision:
            raise HTTPException(409, "Состав замен изменился. Проверьте архив ещё раз.")

    blueprints = pack.blueprints
    wiring = pack.wiring
    design = pack.design
    name = report["name"]
    description = report["description"]

    added_blocks = 0
    if blueprints:
        added_blocks, _total = await _merge_blueprints_into_landing(session, blueprints)

    added_screens = 0
    if wiring:
        added_screens, _linked = await _merge_wiring_into_landing(session, wiring)

    pack_id = ""
    pages_count = report["pages"]
    has_design = pages_count > 0
    if has_design:
        pack_id = "c" + uuid4().hex[:20]
        await store_pack_design(
            session, pack_id, design, meta={"name": name, "description": description, "custom": True}
        )

    if not blueprints and not has_design and not wiring:
        raise HTTPException(status_code=400, detail="В архиве нет ни blocks.json, ни design.json")

    await session.flush()
    await bump_site_revision(session)
    await _audit_web_admin(
        session, _identity, "design.import_pack_zip", entity_type="pack", entity_id=pack_id or "blocks"
    )
    return {
        "ok": True,
        "id": pack_id,
        "name": name,
        "addedBlocks": added_blocks,
        "pages": pages_count,
        "screens": added_screens,
    }


@router.post("/api/web/packs/import-file")
async def import_pack_file(
    request: Request,
    session: AsyncSession = Depends(get_session),
    _identity=Depends(verify_identity_designer),
):
    """Импортирует блоки и дизайн из файла как устанавливаемый пользовательский набор."""
    from uuid import uuid4

    from database.web_default_seed import store_pack_design

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Некорректный файл набора (ожидается JSON)") from None
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Некорректный формат файла набора")
    meta = body.get("meta") if isinstance(body.get("meta"), dict) else {}
    name = str(meta.get("name") or "Импортированный набор").strip() or "Импортированный набор"
    description = str(meta.get("description") or "").strip()
    blueprints = body.get("blueprints") if isinstance(body.get("blueprints"), list) else []
    design = body.get("design") if isinstance(body.get("design"), dict) else {}

    added_blocks = 0
    if blueprints:
        added_blocks, _total = await _merge_blueprints_into_landing(session, blueprints)

    pack_id = ""
    pages_count = 0
    has_design = any(not k.startswith("_") and isinstance(v, list) for k, v in design.items())
    if has_design:
        pack_id = "c" + uuid4().hex[:20]
        await store_pack_design(
            session, pack_id, design, meta={"name": name, "description": description, "custom": True}
        )
        pages_count = sum(1 for k, v in design.items() if not k.startswith("_") and isinstance(v, list))

    if not blueprints and not has_design:
        raise HTTPException(status_code=400, detail="Файл набора пуст: нет ни блоков, ни дизайна")

    await session.flush()
    await bump_site_revision(session)
    await _audit_web_admin(
        session, _identity, "design.import_pack_file", entity_type="pack", entity_id=pack_id or "blocks"
    )
    return {"ok": True, "id": pack_id, "name": name, "addedBlocks": added_blocks, "pages": pages_count}


@router.delete("/api/web/packs/{pack}")
async def delete_custom_pack(
    pack: str,
    session: AsyncSession = Depends(get_session),
    _identity=Depends(verify_identity_designer),
):
    """Удаляет свой набор (встроенные удалять нельзя)."""
    if pack in _BUILTIN_PACK_IDS or not await _valid_design_pack_id(pack):
        raise HTTPException(status_code=400, detail="Нельзя удалить встроенный набор")
    from database.web_default_seed import delete_pack_design

    removed = await delete_pack_design(session, pack)
    await session.flush()
    if not removed:
        raise HTTPException(status_code=404, detail="Набор не найден")
    await _audit_web_admin(session, _identity, "design.delete_pack", entity_type="pack", entity_id=pack)
    return {"ok": True, "pack": pack}


@router.post("/api/web/packs/{pack}/install")
async def install_pack_design_endpoint(
    pack: str,
    session: AsyncSession = Depends(get_session),
    _identity=Depends(verify_identity_designer),
):
    """Устанавливает (восстанавливает) дизайн набора. Для «default» — встроенный seed."""
    if not await _valid_design_pack_id(pack):
        raise HTTPException(status_code=400, detail="Некорректный id набора")
    try:
        if pack == "default":
            from database.web_default_seed import seed_default_site

            seeded = await seed_default_site(session, force=True)
        else:
            from database.web_default_seed import install_pack_design

            seeded = await install_pack_design(session, pack)
            if not seeded:
                raise HTTPException(status_code=404, detail="Для этого набора ещё не сохранён дизайн")
        await session.flush()
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("[Site:Packs] Установка оформления набора сорвалась: %s", e)
        raise HTTPException(status_code=500, detail=f"install_pack_design: {type(e).__name__}: {e}") from e
    await bump_site_revision(session)
    await _audit_web_admin(session, _identity, "design.install_pack", entity_type="pack", entity_id=pack)
    return {"ok": True, "pack": pack, "seeded": seeded}


@router.get("/api/web/admin-audit")
async def web_admin_audit(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    session: AsyncSession = Depends(get_session),
    _identity=Depends(verify_identity_designer),
):
    """Журнал действий админов над сайтом (event_type=web_admin_action)."""
    from database.models import Identity
    from database.models.audit import AuditEvent

    base = AuditEvent.event_type == "web_admin_action"
    total = await session.scalar(select(func.count()).select_from(AuditEvent).where(base))
    rows = (
        (
            await session.execute(
                select(AuditEvent)
                .where(base)
                .order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc())
                .limit(limit)
                .offset(offset)
            )
        )
        .scalars()
        .all()
    )

    ident_ids = {r.actor_identity_id for r in rows if r.actor_identity_id}
    emails: dict[str, str | None] = {}
    if ident_ids:
        eres = await session.execute(select(Identity.id, Identity.email).where(Identity.id.in_(ident_ids)))
        emails = dict(eres.all())

    items = [
        {
            "id": r.id,
            "action": r.path_or_handler,
            "entity_type": r.entity_type,
            "entity_id": r.entity_id,
            "result": r.result,
            "actor_email": emails.get(r.actor_identity_id),
            "actor_tg_id": r.actor_tg_id,
            "metadata": r.metadata_,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]
    return {"total": int(total or 0), "items": items}


_BOT_LOG_PATH = Path("logs/logging.log")
_SITE_LOG_PATH = Path("logs/site.log")
_LEVEL_RANK = {"DEBUG": 0, "TRACE": 0, "INFO": 1, "SUCCESS": 1, "WARNING": 2, "ERROR": 3, "CRITICAL": 4}


def _tail_lines(path: Path, max_lines: int) -> list[str]:
    try:
        if not path.exists():
            return []
        size = path.stat().st_size
        chunk = min(size, 512 * 1024)
        with path.open("rb") as f:
            if chunk < size:
                f.seek(size - chunk)
            data = f.read()
        lines = data.decode("utf-8", errors="replace").splitlines()
        if chunk < size and lines:
            lines = lines[1:]
        return lines[-max_lines:]
    except Exception:
        return []


def _parse_log_line(raw: str) -> dict:
    parts = raw.split(" | ", 3)
    if len(parts) >= 3 and parts[1].strip().upper() in _LEVEL_RANK:
        ts = parts[0].strip()
        level = parts[1].strip().upper()
        loc = parts[2].strip() if len(parts) == 4 else ""
        msg = (parts[3] if len(parts) == 4 else parts[2]).strip()
        return {"ts": ts, "level": level, "loc": loc, "text": msg}
    up = raw.upper()
    level = "INFO"
    for token, mapped in (
        ("CRITICAL", "CRITICAL"),
        ("ERROR", "ERROR"),
        ("WARNING", "WARNING"),
        ("WARN", "WARNING"),
        ("DEBUG", "DEBUG"),
    ):
        if token in up:
            level = mapped
            break
    text = raw.strip()
    stamp = re.match(r"^(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d+)?)\s+", text)
    if stamp:
        return {"ts": stamp.group(1), "level": level, "loc": "", "text": text[stamp.end() :]}
    return {"ts": "", "level": level, "loc": "", "text": text}


def _is_api_log(entry: dict) -> bool:
    text = entry.get("text") or ""
    return "[Site" in text or "[API]" in text or "log_api_access" in (entry.get("loc") or "")


def _site_log_token() -> str:
    return _plugin_builder_token()


async def _fetch_site_log_lines(max_lines: int) -> tuple[list[str], bool, str | None]:
    from core.settings.web_config import get_site_url

    base = (get_site_url() or "").rstrip("/")
    token = _site_log_token()
    if not base:
        logger.warning("[Site:Logs] Адрес сайта не задан (Настройки → Сайт), логи сайта не запрошены")
        return [], False, "SITE_URL не задан (Настройки → Сайт)."
    if not token:
        logger.warning("[Site:Logs] Токен доступа к сайту не задан (config.py / WEB_CONFIG), логи сайта не запрошены")
        return [], False, "PLUGIN_BUILDER_TOKEN не задан на боте (config.py / WEB_CONFIG)."
    import aiohttp

    url = f"{base}/api/internal/site-log?limit={max_lines}"
    try:
        timeout = aiohttp.ClientTimeout(total=8)
        async with aiohttp.ClientSession(timeout=timeout) as http:
            async with http.get(url, headers={"Authorization": f"Bearer {token}"}) as resp:
                if resp.status != 200:
                    body = (await resp.text())[:200]
                    logger.warning(
                        "[Site:Logs] Сайт {} ответил кодом {} (длина токена {}); ответ: {}",
                        url,
                        resp.status,
                        len(token),
                        body,
                    )
                    if resp.status in (401, 403):
                        return (
                            [],
                            False,
                            "Токен не подошёл: PLUGIN_BUILDER_TOKEN на боте и в веб-аппе различаются (или пуст в одном из них).",
                        )
                    return [], False, f"Веб-апп вернул HTTP {resp.status} на запрос логов сайта."
                data = await resp.json()
        if not isinstance(data, dict):
            return [], False, "Веб-апп вернул некорректный ответ."
        lines = data.get("lines") if isinstance(data.get("lines"), list) else []
        return [str(line) for line in lines], bool(data.get("available", True)), None
    except Exception as e:
        logger.warning("[Site:Logs] Запрос логов сайта по адресу {} не удался: {}: {}", url, type(e).__name__, e)
        return [], False, f"Не удалось связаться с веб-аппом ({type(e).__name__}). Проверь SITE_URL."


def _api_logging_enabled() -> bool:
    try:
        from settings.config import API_LOGGING

        return bool(API_LOGGING)
    except Exception:
        return True


@router.get("/api/web/logs")
@router.get("/logs")
async def get_logs(
    source: str = Query("bot"),
    limit: int = Query(200, ge=1, le=1000),
    level: str = Query("all"),
    _identity=Depends(verify_identity_designer),
):
    note: str | None = None
    if source == "site":
        browser_lines, browser_available, note = await _fetch_site_log_lines(min(limit * 3, 6000))
        backend_lines = _tail_lines(_SITE_LOG_PATH, min(limit * 3, 6000))
        entries = [_parse_log_line(line) for line in (*backend_lines, *browser_lines) if line.strip()]
        entries.sort(key=lambda e: e["ts"])
        available = browser_available or _SITE_LOG_PATH.exists()
    else:
        raw_lines = _tail_lines(_BOT_LOG_PATH, min(limit * 6, 6000))
        available = _BOT_LOG_PATH.exists()
        entries = [_parse_log_line(line) for line in raw_lines if line.strip()]
    if source == "api":
        entries = [e for e in entries if _is_api_log(e)]
        if not _api_logging_enabled():
            note = "API-логирование отключено в конфиге (API_LOGGING=False)."
    elif source == "bot":
        entries = [e for e in entries if not _is_api_log(e)]
    min_rank = {"warn": 2, "error": 3}.get(level, 0)
    if min_rank:
        entries = [e for e in entries if _LEVEL_RANK.get(e["level"], 1) >= min_rank]
    return {"source": source, "available": available, "entries": entries[-limit:], "note": note}


@router.get("/api/web/logs/health")
@router.get("/logs/health")
async def get_logs_health(_identity=Depends(verify_identity_designer)):
    out: dict = {}

    def _count(entries: list[dict]) -> dict:
        errors = warnings = 0
        for e in entries:
            rank = _LEVEL_RANK.get(e["level"], 1)
            if rank >= 3:
                errors += 1
            elif rank == 2:
                warnings += 1
        return {"errors": errors, "warnings": warnings, "lines": len(entries)}

    bot_lines = [_parse_log_line(line) for line in _tail_lines(_BOT_LOG_PATH, 500) if line.strip()]
    bot_available = _BOT_LOG_PATH.exists()
    out["api"] = {"available": bot_available, **_count([e for e in bot_lines if _is_api_log(e)])}
    out["bot"] = {"available": bot_available, **_count([e for e in bot_lines if not _is_api_log(e)])}

    browser_raw, browser_available, _site_note = await _fetch_site_log_lines(500)
    site_raw = [*_tail_lines(_SITE_LOG_PATH, 500), *browser_raw]
    site_lines = [_parse_log_line(line) for line in site_raw if line.strip()]
    out["site"] = {"available": browser_available or _SITE_LOG_PATH.exists(), **_count(site_lines)}
    try:
        from utils.versioning import get_version

        out["botVersion"] = get_version(include_git_info=True)
    except Exception:
        out["botVersion"] = ""
    return out


@router.get("/api/web/node-status")
async def web_node_status(request: Request, session: AsyncSession = Depends(get_session)):
    """Возвращает статусы серверов, доступных по подпискам текущего клиента."""
    from api.depends import (
        _identity_from_auth_cache,
        _read_auth_cookie,
        _store_auth_cache,
        bind_identity_actor,
        hash_token,
    )
    from api.shared.billing_actor import resolve_billing_user_id
    from api.v2.routes.keys._common import resolve_user_squad_uuids
    from core.redis_cache import cache_get, cache_key, cache_set
    from services.remnawave_monitor import get_client_node_statuses

    token = _read_auth_cookie(request)
    if not token:
        return {"nodes": []}
    token_hash = hash_token(token)
    identity = await _identity_from_auth_cache(session, request, token_hash)
    if identity is None:
        identity = await _identity_from_cookie(session, request)
        if identity is None:
            return {"nodes": []}
        actor = await bind_identity_actor(request, session, identity)
        await _store_auth_cache(request, token_hash, identity, actor)
    billing_user_id = await resolve_billing_user_id(request, identity, session)

    squads_key = cache_key("user_squads", billing_user_id)
    cached_squads = await cache_get(squads_key)
    if isinstance(cached_squads, list):
        squads = set(cached_squads)
    else:
        squads = await resolve_user_squad_uuids(session, billing_user_id)
        await cache_set(squads_key, sorted(squads), 300)
    if not squads:
        return {"nodes": []}
    return {"nodes": await get_client_node_statuses(session, allowed_squad_uuids=squads)}


@router.get("/api/web/maintenance")
async def get_web_maintenance(
    session: AsyncSession = Depends(get_session),
    identity=Depends(verify_identity_designer),
):
    from core.settings.web_config import WEB_CONFIG

    return {"enabled": bool(WEB_CONFIG.get("WEB_MAINTENANCE_MODE", False))}


@router.post("/api/web/maintenance")
async def set_web_maintenance(
    payload: dict,
    session: AsyncSession = Depends(get_session),
    identity=Depends(verify_identity_designer),
):
    from core.settings.web_config import update_web_config

    enabled = bool((payload or {}).get("enabled"))
    await update_web_config(session, {"WEB_MAINTENANCE_MODE": enabled})
    return {"enabled": enabled}


@router.get("/api/web/node-status/admin")
async def web_node_status_admin(
    session: AsyncSession = Depends(get_session),
    identity=Depends(verify_identity_designer),
):
    """Полный список нод для редактора блока — только админ."""
    from services.remnawave_monitor import get_client_node_statuses

    return {"nodes": await get_client_node_statuses(session)}


@router.get("/api/web/analytics/marketing")
async def marketing_settings(
    session: AsyncSession = Depends(get_session),
    _identity=Depends(verify_identity_admin),
):
    from database.settings import get_setting

    return MarketingSettings.model_validate(await get_setting(session, SETTING_KEY, {}))


@router.post("/api/web/analytics/marketing")
async def update_marketing_settings(
    payload: MarketingSettings,
    session: AsyncSession = Depends(get_session),
    identity=Depends(verify_identity_admin),
):
    from database.settings import set_setting

    await set_setting(
        session, SETTING_KEY, payload.model_dump(by_alias=True), description="Аналитика и маркетинг сайта"
    )
    await _audit_web_admin(session, identity, "analytics.marketing", entity_type="site", entity_id="marketing")
    return payload
