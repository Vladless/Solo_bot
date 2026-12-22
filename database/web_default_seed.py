from collections import Counter
from datetime import datetime

from sqlalchemy import Text, cast, delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import undefer

from core.executor import run_io
from database.models.admin import Setting
from database.models.web import WebBlock, WebFlow, WebPage, WebPageVariant, WebPageVariantBlock, WebTheme
from database.timestamps import utc_now_naive
from database.web_layout import KNOWN_PAGE_SLUGS
from logger import logger


DEFAULT_VARIANT_KEY = "default"
DEFAULT_VARIANT_NAME = "Основной"
PACK_DESIGN_SETTING_PREFIX = "pack_design:"


def _load_pack_site_file(pack_id: str) -> dict | None:
    """Дизайн набора берётся из установленного пака — в репозитории бота их больше нет."""
    from services.web.packs import load_pack_seed

    return load_pack_seed(pack_id)


def has_builtin_pack_file(pack_id: str) -> bool:
    return _load_pack_site_file(pack_id) is not None


DEFAULT_PACK_ID = "default"


async def _pack_update_available(pack_id: str) -> bool:
    """Правда, если каталог наборов знает строго более новую версию, чем установленная локально."""
    try:
        from core.rpc import get_entitled_pack_meta, refresh_entitled_packs
        from services.web.packs import installed_pack_version, is_newer_version

        await refresh_entitled_packs()
        available = str((get_entitled_pack_meta().get(pack_id) or {}).get("version") or "").strip()
        return bool(available) and is_newer_version(available, installed_pack_version(pack_id))
    except Exception as e:
        logger.warning("[Seed] Проверка версии набора {} не удалась: {}", pack_id, e)
        return False


async def _ensure_pack_seed(pack_id: str, refresh: bool = False, *, preserve_installed: bool = False) -> dict | None:
    """Получает дизайн, сохраняя установленную сборку при смене оформления."""
    from services.web.packs import download_and_install_pack, installed_pack_has_blocks, load_pack_seed

    seed = load_pack_seed(pack_id)
    if preserve_installed and (seed is not None or installed_pack_has_blocks(pack_id)):
        return seed
    if seed is not None:
        if not installed_pack_has_blocks(pack_id):
            result = await download_and_install_pack(pack_id)
            if result.ok:
                return load_pack_seed(pack_id)
            logger.warning("[Seed] Набор {} стоит без блоков, обновить не удалось: {}", pack_id, result.error)
        if refresh and await _pack_update_available(pack_id):
            result = await download_and_install_pack(pack_id)
            if result.ok:
                return load_pack_seed(pack_id)
            logger.warning(
                "[Seed] Обновление набора {} не удалось, оставляю локальную версию: {}", pack_id, result.error
            )
        return seed

    result = await download_and_install_pack(pack_id)
    if not result.ok:
        logger.error("[Seed] Не удалось получить набор {}: {}", pack_id, result.error)
        return None
    return load_pack_seed(pack_id)


async def _ensure_default_pack(refresh: bool = False, *, preserve_installed: bool = False) -> dict | None:
    return await _ensure_pack_seed(DEFAULT_PACK_ID, refresh=refresh, preserve_installed=preserve_installed)


async def ensure_default_pack_installed() -> None:
    """При старте: у сайта должен стоять набор «Стандарт» с блоками — без него страницы нечем рисовать."""
    from services.web.packs import download_and_install_pack, installed_pack_has_blocks

    if installed_pack_has_blocks(DEFAULT_PACK_ID):
        return
    result = await download_and_install_pack(DEFAULT_PACK_ID)
    if result.ok:
        logger.info("[Site:Packs] Набор «Стандарт» установлен, версия {}", result.version)
        return
    logger.error("[Site:Packs] Набор «Стандарт» не установлен: {}", result.error)


def _split_site(raw: dict | None) -> tuple[dict, dict, list]:
    """Разбирает сид на (токены темы, страницы, flow)."""
    if not isinstance(raw, dict):
        return {}, {}, []
    theme = raw.get("_theme") or {}
    pages = {k: v for k, v in raw.items() if not k.startswith("_") and isinstance(v, list)}
    flows = raw.get("_flows") or []
    return theme, pages, flows


BLACK_ORANGE_THEME = {
    "primary": "#FF7A1A",
    "background": "#0A0A0A",
    "foreground": "#F2F2F2",
    "surfaceOpacity": 1,
}


def _apply_runtime_links(theme_tokens: dict) -> dict:
    try:
        from settings.config import SUPPORT_CHAT_URL, USERNAME_BOT
    except Exception:
        return theme_tokens
    footer = theme_tokens.get("footer")
    if not isinstance(footer, dict):
        return theme_tokens
    bot_url = f"https://telegram.me/{USERNAME_BOT}" if USERNAME_BOT else ""
    support_url = SUPPORT_CHAT_URL or bot_url
    links = footer.get("links")
    if isinstance(links, list):
        for link in links:
            if not isinstance(link, dict):
                continue
            label = str(link.get("label", "")).strip().lower()
            if label in ("бот", "bot") and bot_url:
                link["href"] = bot_url
            elif label in ("поддержка", "support") and support_url:
                link["href"] = support_url
    return theme_tokens


def merge_theme_tokens(base: dict, overlay: dict) -> dict:
    """Накладывает токены поверх существующих, сохраняя содержимое вложенных секций вроде header и footer."""
    out = dict(base)
    for key, value in overlay.items():
        current = out.get(key)
        if isinstance(current, dict) and isinstance(value, dict):
            out[key] = merge_theme_tokens(current, value)
        else:
            out[key] = value
    return out


def merge_design_theme_tokens(base: dict, overlay: dict) -> dict:
    """Меняет оформление, убирая обвязку прежнего набора."""
    cleaned = dict(base)
    for key in (
        "chromePack",
        "pageChrome",
        "cabinetNavTemplate",
        "splashEnabled",
        "splashTarget",
        "splashVariant",
        "splashLogoUrl",
        "splashDurationMs",
        "splashTemplate",
        "splashCss",
    ):
        cleaned.pop(key, None)
    for slot in ("header", "footer"):
        config = cleaned.get(slot)
        if isinstance(config, dict):
            cleaned[slot] = {key: value for key, value in config.items() if key != "template"}
    wiring = cleaned.get("customPackWiring")
    chrome = wiring.get("chrome") if isinstance(wiring, dict) else None
    if isinstance(chrome, dict):
        cleaned["customPackWiring"] = {
            **wiring,
            "chrome": {key: value for key, value in chrome.items() if key not in ("header", "footer")},
        }
    light = cleaned.get("lightModeTokens")
    if isinstance(light, dict):
        cleaned["lightModeTokens"] = merge_design_theme_tokens(light, {})
    return merge_theme_tokens(cleaned, overlay)


def _apply_support_links_to_pages(pages: dict) -> None:
    try:
        from settings.config import SUPPORT_CHAT_URL, USERNAME_BOT
    except Exception:
        return
    bot_url = f"https://telegram.me/{USERNAME_BOT}" if USERNAME_BOT else ""
    support_url = SUPPORT_CHAT_URL or bot_url
    if not support_url:
        return

    def walk(obj):
        if isinstance(obj, dict):
            if obj.get("telegramUsername") == "solonet_sup":
                obj["telegramUsername"] = None
                obj["linkType"] = "url"
                obj["href"] = support_url
            if obj.get("href") == "https://telegram.me/solonet_sup":
                obj["href"] = support_url
            for value in obj.values():
                walk(value)
        elif isinstance(obj, list):
            for item in obj:
                walk(item)

    walk(pages)


async def seed_default_site(session: AsyncSession, force: bool = False) -> bool:
    """Устанавливает стандартный сайт в пустую базу или принудительно обновляет его."""
    if not force:
        existing = await session.execute(select(func.count(WebPageVariantBlock.id)))
        if (existing.scalar() or 0) > 0:
            return False

    builds = await run_io(_installed_pack_builds) if force else None
    theme, pages, flows = _split_site(await _ensure_default_pack(preserve_installed=force))
    if not pages:
        return False
    theme_tokens = theme or BLACK_ORANGE_THEME
    theme_tokens = _apply_runtime_links(theme_tokens)
    if force:
        await store_site_snapshot(session, reason="установка дефолтного дизайна", builds=builds)
    return await _apply_site(session, theme_tokens, pages, flows, force, page_themes=None, record_install=force)


async def _apply_site(
    session: AsyncSession,
    theme_tokens: dict,
    pages: dict,
    flows: list,
    force: bool,
    page_themes: dict | None = None,
    global_theme: dict | None = None,
    record_install: bool = False,
) -> bool:
    """Сохраняет страницы, темы и сценарии распакованного сайта."""
    page_themes = page_themes or {}
    _apply_support_links_to_pages(pages)
    seeded = False
    added_pages = []
    added_variants = {}
    applied_flows = {}
    for slug, blocks in pages.items():
        page_theme = page_themes.get(slug)
        page_theme_tokens = dict(page_theme) if isinstance(page_theme, dict) else dict(theme_tokens)
        page = (await session.execute(select(WebPage).where(WebPage.slug == slug))).scalar_one_or_none()
        if page is None:
            session.add(WebPage(slug=slug, title=slug))
            await session.flush()
            added_pages.append(slug)

        variant = (
            await session.execute(
                select(WebPageVariant).where(
                    WebPageVariant.page_slug == slug,
                    WebPageVariant.variant_key == DEFAULT_VARIANT_KEY,
                )
            )
        ).scalar_one_or_none()
        if variant is None:
            variant = WebPageVariant(
                page_slug=slug,
                variant_key=DEFAULT_VARIANT_KEY,
                name=DEFAULT_VARIANT_NAME,
                is_active=True,
                theme_tokens=dict(page_theme_tokens),
            )
            session.add(variant)
            await session.flush()
            added_variants[slug] = variant.id
        else:
            variant.is_active = True
            variant.theme_tokens = dict(page_theme_tokens)
            if force:
                variant.pack_overrides = None
                await session.execute(delete(WebPageVariantBlock).where(WebPageVariantBlock.variant_id == variant.id))

        if force:
            await session.execute(
                update(WebPageVariant)
                .where(
                    WebPageVariant.page_slug == slug,
                    WebPageVariant.variant_key != DEFAULT_VARIANT_KEY,
                )
                .values(is_active=False)
            )

        for order, block in enumerate(blocks):
            session.add(
                WebPageVariantBlock(
                    variant_id=variant.id,
                    order=order,
                    type=block["type"],
                    data=dict(block["data"]),
                )
            )
        seeded = True

    if global_theme:
        rest = (
            (
                await session.execute(
                    select(WebPageVariant).where(
                        WebPageVariant.page_slug.notin_(list(pages.keys()) or [""]),
                        WebPageVariant.variant_key == DEFAULT_VARIANT_KEY,
                    )
                )
            )
            .scalars()
            .all()
        )
        for variant in rest:
            variant.theme_tokens = merge_design_theme_tokens(dict(variant.theme_tokens or {}), global_theme)
            seeded = True

    for flow in flows:
        if not isinstance(flow, dict):
            continue
        fid = str(flow.get("id") or "").strip()
        if not fid:
            continue
        nodes = list(flow.get("nodes") or [])
        edges = list(flow.get("edges") or [])
        name = flow.get("name") or fid
        entry = flow.get("entry_node_id", flow.get("entryNodeId"))
        existing = await session.get(WebFlow, fid)
        if existing is None:
            existing = WebFlow(id=fid, name=name, nodes=nodes, edges=edges, entry_node_id=entry, version=1)
            session.add(existing)
            seeded = True
        elif force:
            existing.name = name
            existing.replace_graph(nodes, edges)
            existing.entry_node_id = entry
            existing.version = (existing.version or 0) + 1
            seeded = True
        applied_flows[fid] = existing

    await session.flush()
    if record_install:
        snapshot = await session.get(Setting, _snapshot_key(session))
        snapshot.value = {
            **snapshot.value,
            "applied": {
                "pages": list(pages),
                "global_theme": bool(global_theme),
                "added_pages": added_pages,
                "added_variants": added_variants,
                "flows": {fid: flow.updated_at.isoformat() for fid, flow in applied_flows.items()},
            },
        }
        await session.flush()
    return seeded


def seed_worthy_slug(slug: str, has_blocks: bool) -> bool:
    """Проверяет, подходит ли страница для включения в шаблон сайта."""
    if has_blocks:
        return True
    return slug in set(KNOWN_PAGE_SLUGS)


def active_page_variant_query(slug: str):
    """Выбирает публикуемый вариант в порядке просмотра без A/B-привязки."""
    return (
        select(WebPageVariant)
        .where(WebPageVariant.page_slug == slug)
        .order_by(WebPageVariant.is_active.desc(), WebPageVariant.created_at, WebPageVariant.variant_key)
        .limit(1)
    )


async def capture_current_site(session: AsyncSession, *, active: bool = False) -> dict:
    """Сохраняет базовые варианты для отката или активные для экспорта."""
    out: dict = {}
    page_themes: dict = {}
    global_theme: dict | None = None
    pages = (await session.execute(select(WebPage))).scalars().all()
    for page in pages:
        query = (
            active_page_variant_query(page.slug)
            if active
            else select(WebPageVariant).where(
                WebPageVariant.page_slug == page.slug,
                WebPageVariant.variant_key == DEFAULT_VARIANT_KEY,
            )
        )
        variant = (await session.execute(query)).scalar_one_or_none()
        if variant is None:
            if not active:
                continue
            legacy = await session.get(WebTheme, page.slug)
            tokens = dict(legacy.tokens or {}) if legacy else {}
            block_query = select(WebBlock).where(WebBlock.page_slug == page.slug).order_by(WebBlock.order, WebBlock.id)
        else:
            tokens = dict(variant.theme_tokens or {})
            block_query = (
                select(WebPageVariantBlock)
                .where(WebPageVariantBlock.variant_id == variant.id)
                .order_by(WebPageVariantBlock.order.asc())
            )
        blocks = (await session.execute(block_query)).scalars().all()
        if not seed_worthy_slug(page.slug, bool(blocks)):
            continue
        page_themes[page.slug] = tokens
        if page.slug == "landing":
            global_theme = tokens
        out[page.slug] = [{"type": b.type, "data": dict(b.data or {})} for b in blocks]
    out["_theme"] = global_theme or (next(iter(page_themes.values()), {}) if page_themes else {})
    out["_page_themes"] = page_themes
    out["_global_theme"] = dict(out["_theme"])
    out["_flows"] = await _capture_flows(session)
    return out


async def _capture_flows(session: AsyncSession) -> list:
    flows = (await session.execute(select(WebFlow))).scalars().all()
    return [
        {
            "id": f.id,
            "name": f.name,
            "nodes": list(f.nodes or []),
            "edges": list(f.edges or []),
            "entry_node_id": f.entry_node_id,
        }
        for f in flows
    ]


async def store_pack_design(session: AsyncSession, pack_id: str, site: dict, meta: dict | None = None) -> None:
    payload = dict(site)
    if meta is not None:
        payload["_meta"] = meta
    key = f"{PACK_DESIGN_SETTING_PREFIX}{pack_id}"
    setting = (await session.execute(select(Setting).where(Setting.key == key))).scalar_one_or_none()
    if setting is None:
        session.add(Setting(key=key, value=payload, description=f"Сохранённый дизайн набора {pack_id}"))
    else:
        setting.value = payload
    await session.flush()


SITE_SNAPSHOT_SETTING_KEY = "site_snapshot:before_design"


def _snapshot_key(session):
    schema = session.info.get("site_schema")
    return f"{SITE_SNAPSHOT_SETTING_KEY}:{schema}" if schema else SITE_SNAPSHOT_SETTING_KEY


def _installed_pack_builds() -> dict:
    """Фиксирует версии и идентификаторы сборок, с которыми работал дизайн."""
    from services.web.packs import list_installed_packs

    return {
        pack["id"]: {key: pack.get(key) for key in ("version", "buildId", "installRevision")}
        for pack in list_installed_packs(include_revision=True)
    }


async def store_site_snapshot(session: AsyncSession, reason: str, *, builds: dict | None = None) -> dict:
    """Запоминает все варианты сайта до замены дизайна."""
    setting = (
        await session.execute(select(Setting).where(Setting.key == _snapshot_key(session)).with_for_update())
    ).scalar_one_or_none()
    site = {"_flows": await _capture_flows(session)}
    variants = (
        (await session.execute(select(WebPageVariant).options(undefer(WebPageVariant.pack_overrides)))).scalars().all()
    )
    by_id = {}
    for variant in variants:
        record = {
            "id": variant.id,
            "variant_key": variant.variant_key,
            "name": variant.name,
            "is_active": variant.is_active,
            "created_at": variant.created_at.isoformat() if variant.created_at else None,
            "theme_tokens": variant.theme_tokens,
            "blocks": [],
        }
        if variant.pack_overrides:
            record["pack_overrides"] = variant.pack_overrides
        site.setdefault(variant.page_slug, []).append(record)
        by_id[variant.id] = record
    for block in (await session.execute(select(WebPageVariantBlock))).scalars():
        if block.variant_id not in by_id:
            continue
        by_id[block.variant_id]["blocks"].append({
            "id": block.id,
            "order": block.order,
            "type": block.type,
            "data": block.data,
        })
    payload = {
        "version": 2,
        "site": site,
        "builds": await run_io(_installed_pack_builds) if builds is None else builds,
        "reason": reason,
        "taken_at": utc_now_naive().isoformat(timespec="seconds"),
    }
    if setting is None:
        session.add(
            Setting(
                key=_snapshot_key(session),
                value=payload,
                description="Снимок сайта перед установкой дизайна набора",
            )
        )
    else:
        setting.value = payload
    await session.flush()
    return payload


async def load_site_snapshot(session: AsyncSession, *, for_update: bool = False) -> dict | None:
    query = select(Setting).where(Setting.key == _snapshot_key(session))
    if for_update:
        query = query.with_for_update()
    setting = (await session.execute(query)).scalar_one_or_none()
    value = setting.value if setting is not None else None
    return value if isinstance(value, dict) else None


async def restore_site_snapshot(session: AsyncSession) -> bool:
    """Возвращает сайт к снимку, снятому перед установкой дизайна."""
    payload = await load_site_snapshot(session, for_update=True)
    site = (payload or {}).get("site")
    if not isinstance(site, dict) or not site:
        return False
    if payload.get("version", 1) == 1:
        return await _apply_captured_site(session, site)
    if payload.get("version") != 2:
        return False

    applied = payload.get("applied")
    pages = set(applied["pages"]) if applied else set(site) - {"_flows"}
    if applied:
        await _remove_design_additions(session, applied, {flow["id"] for flow in site["_flows"]})
    for slug, variants in site.items():
        if slug == "_flows":
            continue
        if slug in pages:
            await _restore_page_variants(session, slug, variants)
        elif applied and applied["global_theme"]:
            for saved in variants:
                if saved["variant_key"] == DEFAULT_VARIANT_KEY:
                    await session.execute(
                        update(WebPageVariant)
                        .where(WebPageVariant.id == saved["id"])
                        .values(theme_tokens=saved["theme_tokens"])
                    )

    flows = {flow["id"]: flow for flow in site["_flows"]}
    affected = set(applied["flows"]) if applied else set(flows)
    await _apply_site(session, {}, {}, [flows[fid] for fid in affected if fid in flows], force=True)
    return True


async def _remove_design_additions(session: AsyncSession, applied: dict, original_flows: set[str]) -> None:
    """Убирает созданные установкой варианты, пустые страницы и неизменённые сценарии."""
    for slug, variant_id in applied["added_variants"].items():
        removed = await session.execute(
            delete(WebPageVariant).where(WebPageVariant.page_slug == slug, WebPageVariant.id == variant_id)
        )
        if removed.rowcount and slug in applied["added_pages"]:
            await session.execute(
                delete(WebPage).where(
                    WebPage.slug == slug,
                    WebPage.title == slug,
                    ~select(WebPageVariant).where(WebPageVariant.page_slug == slug).exists(),
                    ~select(WebBlock).where(WebBlock.page_slug == slug).exists(),
                    ~select(WebTheme).where(WebTheme.page_slug == slug).exists(),
                )
            )
    for fid, updated_at in applied["flows"].items():
        if fid not in original_flows:
            await session.execute(
                delete(WebFlow).where(WebFlow.id == fid, WebFlow.updated_at == datetime.fromisoformat(updated_at))
            )


async def _restore_page_variants(session: AsyncSession, slug: str, variants: list[dict]) -> None:
    """Возвращает варианты с исходными идентификаторами и привязками блоков."""
    if not await session.get(WebPage, slug):
        session.add(WebPage(slug=slug, title=slug))
        await session.flush()
    current = (await session.execute(select(WebPageVariant).where(WebPageVariant.page_slug == slug))).scalars().all()
    by_key = {variant.variant_key: variant for variant in current}
    for variant in current:
        variant.is_active = False
    for saved in variants:
        key = saved["variant_key"]
        row = by_key.get(key)
        if row is None:
            row = WebPageVariant(id=saved["id"], page_slug=slug, variant_key=key)
            if saved["created_at"]:
                row.created_at = datetime.fromisoformat(saved["created_at"])
            session.add(row)
        else:
            await session.execute(delete(WebPageVariantBlock).where(WebPageVariantBlock.variant_id == row.id))
        row.name = saved["name"]
        row.is_active = saved["is_active"]
        row.theme_tokens = saved["theme_tokens"]
        row.pack_overrides = saved.get("pack_overrides")
        await session.flush()
        for block in saved["blocks"]:
            session.add(WebPageVariantBlock(variant_id=row.id, **block))


def _nested_block_count(data: dict, types: set[str]) -> int:
    """Считает блоки во вложенных массивах, включая группы и модальные окна."""
    count = 0
    stack = [data]
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(node)
        elif isinstance(node, dict):
            children = node.get("blocks")
            if isinstance(children, list):
                count += sum(
                    1
                    for child in children
                    if isinstance(child, dict)
                    and isinstance(child.get("data"), dict)
                    and isinstance(child.get("type"), str)
                    and child["type"] in types
                )
            stack.extend(node.values())
    return count


async def pack_block_usage(session: AsyncSession, block_types: list[str]) -> dict:
    """Сколько блоков набора стоит на сайте и на каких страницах — чтобы удаление не выпотрошило страницы."""
    types = {str(t).strip() for t in block_types if str(t).strip()}
    if not types:
        return {"blocks": 0, "pages": []}
    rows = (
        await session.execute(
            select(WebPageVariant.page_slug, func.count(WebPageVariantBlock.id))
            .join(WebPageVariant, WebPageVariant.id == WebPageVariantBlock.variant_id)
            .where(WebPageVariantBlock.type.in_(types))
            .group_by(WebPageVariant.page_slug)
        )
    ).all()
    counts = Counter({str(slug): int(count) for slug, count in rows})
    nested = await session.execute(
        select(WebPageVariant.page_slug, WebPageVariantBlock.data)
        .join(WebPageVariant, WebPageVariant.id == WebPageVariantBlock.variant_id)
        .where(cast(WebPageVariantBlock.data, Text).contains('"blocks"'))
    )
    for slug, data in nested.all():
        count = _nested_block_count(data, types)
        if count:
            counts[slug] += count
    return {"blocks": counts.total(), "pages": sorted(counts)}


async def delete_pack_design(session: AsyncSession, pack_id: str) -> bool:
    key = f"{PACK_DESIGN_SETTING_PREFIX}{pack_id}"
    setting = (await session.execute(select(Setting).where(Setting.key == key))).scalar_one_or_none()
    if setting is None:
        return False
    await session.delete(setting)
    await session.flush()
    return True


async def list_custom_pack_designs(session: AsyncSession, builtin_ids: set[str]) -> list[dict]:
    """Список своих (не встроенных) сохранённых наборов: [{id, name, description}]."""
    rows = (
        await session.execute(
            select(Setting.key, Setting.value).where(Setting.key.like(f"{PACK_DESIGN_SETTING_PREFIX}%"))
        )
    ).all()
    out: list[dict] = []
    for key, value in rows:
        pack_id = str(key)[len(PACK_DESIGN_SETTING_PREFIX) :]
        if not pack_id or pack_id in builtin_ids:
            continue
        meta = value.get("_meta") if isinstance(value, dict) else None
        meta = meta if isinstance(meta, dict) else {}
        out.append({
            "id": pack_id,
            "name": str(meta.get("name") or pack_id),
            "description": str(meta.get("description") or ""),
        })
    out.sort(key=lambda p: p["name"].lower())
    return out


async def load_pack_design(session: AsyncSession, pack_id: str) -> dict | None:
    key = f"{PACK_DESIGN_SETTING_PREFIX}{pack_id}"
    setting = (await session.execute(select(Setting).where(Setting.key == key))).scalar_one_or_none()
    value = setting.value if setting is not None else None
    return value if isinstance(value, dict) else None


async def capture_and_store_pack_design(
    session: AsyncSession, pack_id: str, name: str | None = None, description: str | None = None
) -> dict:
    site = await capture_current_site(session)
    meta = None
    if name is not None or description is not None:
        meta = {"name": (name or pack_id), "description": (description or ""), "custom": True}
    await store_pack_design(session, pack_id, site, meta=meta)
    return site


async def _apply_captured_site(session: AsyncSession, site: dict, *, record_install: bool = False) -> bool:
    pages = {k: v for k, v in site.items() if not k.startswith("_") and isinstance(v, list)}
    theme = _apply_runtime_links(dict(site.get("_theme") or {}))
    page_themes = site.get("_page_themes") if isinstance(site.get("_page_themes"), dict) else {}
    flows = site.get("_flows") or []
    raw_global = site.get("_global_theme")
    global_theme = dict(raw_global) if isinstance(raw_global, dict) else None
    return await _apply_site(
        session,
        theme,
        pages,
        flows,
        force=True,
        page_themes=page_themes,
        global_theme=global_theme,
        record_install=record_install,
    )


async def install_pack_design(session: AsyncSession, pack_id: str) -> bool:
    """Устанавливает дизайн набора из сохранённого снимка или шаблона набора."""
    builds = await run_io(_installed_pack_builds)
    site = await load_pack_design(session, pack_id)
    if not site:
        site = await _ensure_pack_seed(pack_id, preserve_installed=True)
    if not site:
        return False
    await store_site_snapshot(session, reason=f"установка набора {pack_id}", builds=builds)
    return await _apply_captured_site(session, site, record_install=True)
