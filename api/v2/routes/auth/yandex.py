import hashlib
import hmac
import secrets

from urllib.parse import urlencode

import httpx

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from api.depends import (
    _is_secure_request,
    bind_identity_actor,
    get_session,
    set_auth_cookie,
    set_is_admin_cookie,
)
from api.shared.oauth_state import STATE_TTL_SECONDS, make_state, verify_state
from api.v2.routes.auth._common import _client_ip, safe_return_path, site_callback_url, with_login_marker


_YANDEX_NONCE_COOKIE = "y_oauth_nonce"
from database import identities as idb
from logger import logger


try:
    from settings.config import YANDEX_CLIENT_ID as _YANDEX_CLIENT_ID
except ImportError:
    _YANDEX_CLIENT_ID = ""
try:
    from settings.config import YANDEX_CLIENT_SECRET as _YANDEX_CLIENT_SECRET
except ImportError:
    _YANDEX_CLIENT_SECRET = ""
try:
    from settings.config import YANDEX_REDIRECT_URI as _YANDEX_REDIRECT_URI
except ImportError:
    _YANDEX_REDIRECT_URI = ""
try:
    from settings.config import OAUTH_SUCCESS_URI as _OAUTH_SUCCESS_URI
except ImportError:
    _OAUTH_SUCCESS_URI = "/dashboard"
try:
    from settings.config import API_TOKEN as _API_TOKEN_RAW
except ImportError:
    _API_TOKEN_RAW = ""
_YANDEX_STATE_KEY = str(_API_TOKEN_RAW or "").strip() or secrets.token_hex(32)
_YANDEX_STATE_SECRET = hashlib.sha256(b"oauth-state:yandex:v1:" + _YANDEX_STATE_KEY.encode()).hexdigest()


YANDEX_AUTH_ENDPOINT = "https://oauth.yandex.ru/authorize"
YANDEX_TOKEN_ENDPOINT = "https://oauth.yandex.ru/token"
YANDEX_USERINFO_ENDPOINT = "https://login.yandex.ru/info"


router = APIRouter()


def yandex_configured() -> bool:
    return bool(_YANDEX_CLIENT_ID and _YANDEX_CLIENT_SECRET and _YANDEX_REDIRECT_URI)


@router.get("/yandex/authorize")
async def yandex_authorize(
    request: Request,
    return_to: str = Query(default=""),
    session: AsyncSession = Depends(get_session),
):
    """Начинает OAuth-флоу Яндекс ID: редиректит юзера на consent screen."""
    if not yandex_configured():
        raise HTTPException(status_code=503, detail="Вход через Яндекс не настроен на этом сервере")
    safe_return = safe_return_path(return_to, _OAUTH_SUCCESS_URI)
    state, nonce = make_state(_YANDEX_STATE_SECRET, safe_return)
    params = {
        "client_id": _YANDEX_CLIENT_ID,
        "redirect_uri": site_callback_url(session, _YANDEX_REDIRECT_URI),
        "response_type": "code",
        "state": state,
        "force_confirm": "yes",
    }
    url = f"{YANDEX_AUTH_ENDPOINT}?{urlencode(params)}"
    logger.info("[Site:Auth] Через Яндекс: клиент отправлен на страницу согласия, ip {}", _client_ip(request))
    resp = RedirectResponse(url, status_code=302)
    resp.set_cookie(
        key=_YANDEX_NONCE_COOKIE,
        value=nonce,
        max_age=STATE_TTL_SECONDS,
        path="/",
        httponly=True,
        secure=_is_secure_request(request),
        samesite="lax",
    )
    return resp


@router.get("/yandex/callback")
async def yandex_callback(
    request: Request,
    response: Response,
    code: str = Query(default=""),
    state: str = Query(default=""),
    error: str = Query(default=""),
    session: AsyncSession = Depends(get_session),
):
    """Коллбек Яндекс ID: обмен code → token → userinfo → identity."""
    if not yandex_configured():
        raise HTTPException(status_code=503, detail="Вход через Яндекс не настроен на этом сервере")
    if error:
        logger.warning("[Site:Auth] Яндекс отказал во входе: {}, ip {}", error, _client_ip(request))
        return RedirectResponse(f"/login?error=yandex_{error}", status_code=302)
    if not code or not state:
        raise HTTPException(status_code=400, detail="Отсутствует code или state")
    verified = verify_state(_YANDEX_STATE_SECRET, state, _OAUTH_SUCCESS_URI)
    if verified is None:
        logger.warning("[Site:Auth] Яндекс: метка запроса просрочена или подделана, ip {}", _client_ip(request))
        raise HTTPException(status_code=400, detail="Неверный или просроченный state")
    return_to, state_nonce = verified
    cookie_nonce = (request.cookies.get(_YANDEX_NONCE_COOKIE) or "").strip()
    if not cookie_nonce or not hmac.compare_digest(cookie_nonce, state_nonce):
        logger.warning("[Site:Auth] Яндекс: метка запроса не совпала с куки, ip {}", _client_ip(request))
        raise HTTPException(status_code=400, detail="Неверный или просроченный state")

    async with httpx.AsyncClient(timeout=10.0) as client:
        try:
            token_res = await client.post(
                YANDEX_TOKEN_ENDPOINT,
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "client_id": _YANDEX_CLIENT_ID,
                    "client_secret": _YANDEX_CLIENT_SECRET,
                },
                headers={"Accept": "application/json"},
            )
        except httpx.HTTPError as e:
            logger.warning("[Site:Auth] Яндекс недоступен при обмене кода на токен: {}", e)
            raise HTTPException(status_code=502, detail="Не удалось связаться с Яндекс") from e
        if token_res.status_code != 200:
            logger.warning(
                "[Site:Auth] Яндекс не выдал токен, ответ {}: {}", token_res.status_code, token_res.text[:200]
            )
            raise HTTPException(status_code=401, detail="Яндекс отклонил токен")
        token_payload = token_res.json()
        access_token = token_payload.get("access_token")
        if not access_token:
            raise HTTPException(status_code=401, detail="Яндекс не вернул access_token")

        try:
            info_res = await client.get(
                YANDEX_USERINFO_ENDPOINT,
                headers={"Authorization": f"OAuth {access_token}"},
                params={"format": "json"},
            )
        except httpx.HTTPError as e:
            logger.warning("[Site:Auth] Яндекс недоступен при запросе профиля: {}", e)
            raise HTTPException(status_code=502, detail="Не удалось получить профиль Яндекс") from e

    if info_res.status_code != 200:
        raise HTTPException(status_code=401, detail="Яндекс не вернул профиль")
    info = info_res.json()
    yandex_sub = str(info.get("id") or "").strip()
    email = (info.get("default_email") or "").strip().lower() or None
    if not yandex_sub:
        raise HTTPException(status_code=401, detail="Яндекс не вернул идентификатор пользователя")

    identity = await idb.get_or_create_identity_for_yandex(
        session,
        yandex_sub=yandex_sub,
        email=email,
    )
    fallback_name = " ".join(str(part).strip() for part in (info.get("first_name"), info.get("last_name")) if part)
    display_name = str(info.get("display_name") or fallback_name).strip()[:128]
    username = str(info.get("login") or "").strip().lstrip("@")[:64]
    avatar_url = str(info.get("avatar_url") or info.get("picture") or "").strip()
    if display_name:
        identity.display_name = display_name
    if username:
        identity.username = username
    if avatar_url.startswith("https://"):
        identity.avatar_url = avatar_url[:1024]
    await bind_identity_actor(request, session, identity)
    token = await idb.issue_token_for_identity(session, identity, request=request)
    logger.info(
        "[Site:Auth] Вошёл через Яндекс: клиент {}, внешний id {}, ip {}",
        identity.id,
        yandex_sub,
        _client_ip(request),
    )
    redirect = RedirectResponse(with_login_marker(safe_return_path(return_to, _OAUTH_SUCCESS_URI)), status_code=302)
    redirect.delete_cookie(_YANDEX_NONCE_COOKIE, path="/")
    set_auth_cookie(redirect, token, request)
    set_is_admin_cookie(redirect, identity, request)
    return redirect


@router.get("/yandex/status")
async def yandex_status():
    """Позволяет фронтенду узнать, настроен ли вход через Яндекс на этом сервере."""
    return {"enabled": yandex_configured()}
