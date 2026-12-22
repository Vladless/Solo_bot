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


_GOOGLE_NONCE_COOKIE = "g_oauth_nonce"
from api.v2.routes.auth._common import _client_ip, safe_return_path, site_callback_url, with_login_marker
from database import identities as idb
from logger import logger


try:
    from settings.config import GOOGLE_CLIENT_ID as _GOOGLE_CLIENT_ID
except ImportError:
    _GOOGLE_CLIENT_ID = ""
try:
    from settings.config import GOOGLE_CLIENT_SECRET as _GOOGLE_CLIENT_SECRET
except ImportError:
    _GOOGLE_CLIENT_SECRET = ""
try:
    from settings.config import GOOGLE_REDIRECT_URI as _GOOGLE_REDIRECT_URI
except ImportError:
    _GOOGLE_REDIRECT_URI = ""
try:
    from settings.config import OAUTH_SUCCESS_URI as _OAUTH_SUCCESS_URI
except ImportError:
    _OAUTH_SUCCESS_URI = "/dashboard"
try:
    from settings.config import API_TOKEN as _API_TOKEN_RAW
except ImportError:
    _API_TOKEN_RAW = ""
_GOOGLE_STATE_KEY = str(_API_TOKEN_RAW or "").strip() or secrets.token_hex(32)
_GOOGLE_STATE_SECRET = hashlib.sha256(b"oauth-state:google:v1:" + _GOOGLE_STATE_KEY.encode()).hexdigest()


GOOGLE_AUTH_ENDPOINT = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_ENDPOINT = "https://openidconnect.googleapis.com/v1/userinfo"


router = APIRouter()


def google_configured() -> bool:
    return bool(_GOOGLE_CLIENT_ID and _GOOGLE_CLIENT_SECRET and _GOOGLE_REDIRECT_URI)


@router.get("/google/authorize")
async def google_authorize(
    request: Request,
    return_to: str = Query(default=""),
    session: AsyncSession = Depends(get_session),
):
    """Начинает OAuth-флоу Google: редиректит юзера на Google consent screen."""
    if not google_configured():
        raise HTTPException(status_code=503, detail="Google Sign-In не настроен на этом сервере")
    safe_return = safe_return_path(return_to, _OAUTH_SUCCESS_URI)
    state, nonce = make_state(_GOOGLE_STATE_SECRET, safe_return)
    params = {
        "client_id": _GOOGLE_CLIENT_ID,
        "redirect_uri": site_callback_url(session, _GOOGLE_REDIRECT_URI),
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "access_type": "online",
        "prompt": "select_account",
    }
    url = f"{GOOGLE_AUTH_ENDPOINT}?{urlencode(params)}"
    logger.info("[Site:Auth] Через Google: клиент отправлен на страницу согласия, ip {}", _client_ip(request))
    resp = RedirectResponse(url, status_code=302)
    resp.set_cookie(
        key=_GOOGLE_NONCE_COOKIE,
        value=nonce,
        max_age=STATE_TTL_SECONDS,
        path="/",
        httponly=True,
        secure=_is_secure_request(request),
        samesite="lax",
    )
    return resp


@router.get("/google/callback")
async def google_callback(
    request: Request,
    response: Response,
    code: str = Query(default=""),
    state: str = Query(default=""),
    error: str = Query(default=""),
    session: AsyncSession = Depends(get_session),
):
    """Коллбек Google: обмен code → token → userinfo → identity."""
    if not google_configured():
        raise HTTPException(status_code=503, detail="Google Sign-In не настроен на этом сервере")
    if error:
        logger.warning("[Site:Auth] Google отказал во входе: {}, ip {}", error, _client_ip(request))
        return RedirectResponse(f"/login?error=google_{error}", status_code=302)
    if not code or not state:
        raise HTTPException(status_code=400, detail="Отсутствует code или state")
    verified = verify_state(_GOOGLE_STATE_SECRET, state, _OAUTH_SUCCESS_URI)
    if verified is None:
        logger.warning("[Site:Auth] Google: метка запроса просрочена или подделана, ip {}", _client_ip(request))
        raise HTTPException(status_code=400, detail="Неверный или просроченный state")
    return_to, state_nonce = verified
    cookie_nonce = (request.cookies.get(_GOOGLE_NONCE_COOKIE) or "").strip()
    if not cookie_nonce or not hmac.compare_digest(cookie_nonce, state_nonce):
        logger.warning("[Site:Auth] Google: метка запроса не совпала с куки, ip {}", _client_ip(request))
        raise HTTPException(status_code=400, detail="Неверный или просроченный state")

    async with httpx.AsyncClient(timeout=10.0) as client:
        try:
            token_res = await client.post(
                GOOGLE_TOKEN_ENDPOINT,
                data={
                    "code": code,
                    "client_id": _GOOGLE_CLIENT_ID,
                    "client_secret": _GOOGLE_CLIENT_SECRET,
                    "redirect_uri": site_callback_url(session, _GOOGLE_REDIRECT_URI),
                    "grant_type": "authorization_code",
                },
                headers={"Accept": "application/json"},
            )
        except httpx.HTTPError as e:
            logger.warning("[Site:Auth] Google недоступен при обмене кода на токен: {}", e)
            raise HTTPException(status_code=502, detail="Не удалось связаться с Google") from e
        if token_res.status_code != 200:
            logger.warning(
                "[Site:Auth] Google не выдал токен, ответ {}: {}", token_res.status_code, token_res.text[:200]
            )
            raise HTTPException(status_code=401, detail="Google отклонил токен")
        token_payload = token_res.json()
        access_token = token_payload.get("access_token")
        if not access_token:
            raise HTTPException(status_code=401, detail="Google не вернул access_token")

        try:
            info_res = await client.get(
                GOOGLE_USERINFO_ENDPOINT,
                headers={"Authorization": f"Bearer {access_token}"},
            )
        except httpx.HTTPError as e:
            logger.warning("[Site:Auth] Google недоступен при запросе профиля: {}", e)
            raise HTTPException(status_code=502, detail="Не удалось получить профиль Google") from e

    if info_res.status_code != 200:
        raise HTTPException(status_code=401, detail="Google не вернул профиль")
    info = info_res.json()
    google_sub = str(info.get("sub") or "").strip()
    email = (info.get("email") or "").strip().lower() or None
    email_verified = bool(info.get("email_verified"))
    if not google_sub:
        raise HTTPException(status_code=401, detail="Google не вернул идентификатор пользователя")

    identity = await idb.get_or_create_identity_for_google(
        session,
        google_sub=google_sub,
        email=email if (email and email_verified) else None,
    )
    display_name = str(info.get("name") or "").strip()[:128]
    avatar_url = str(info.get("picture") or "").strip()
    if display_name:
        identity.display_name = display_name
    if avatar_url.startswith("https://"):
        identity.avatar_url = avatar_url[:1024]
    await bind_identity_actor(request, session, identity)
    token = await idb.issue_token_for_identity(session, identity, request=request)
    logger.info(
        "[Site:Auth] Вошёл через Google: клиент {}, внешний id {}, ip {}",
        identity.id,
        google_sub,
        _client_ip(request),
    )
    redirect = RedirectResponse(with_login_marker(safe_return_path(return_to, _OAUTH_SUCCESS_URI)), status_code=302)
    redirect.delete_cookie(_GOOGLE_NONCE_COOKIE, path="/")
    set_auth_cookie(redirect, token, request)
    set_is_admin_cookie(redirect, identity, request)
    return redirect


@router.get("/google/status")
async def google_status():
    """Позволяет фронтенду узнать, настроен ли Google-вход на этом сервере."""
    return {"enabled": google_configured()}
