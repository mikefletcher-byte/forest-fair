"""Server-side VK ID Authorization Code + PKCE flow."""
from __future__ import annotations

import base64
import hashlib
import logging
import re
import secrets
import time
from urllib.parse import urlencode, urlsplit

from aiohttp import ClientError, ClientTimeout, web

from auth_api import get_authenticated_session, validate_csrf_token
from auth_store import AuthStore, IdentityAlreadyLinked, InactiveUser

VK_CALLBACK_PATH = "/api/auth/vk/callback"
DEFAULT_VK_REDIRECT_URI = "https://api.forest-fair.ru" + VK_CALLBACK_PATH
VK_AUTHORIZE_URL = "https://id.vk.ru/authorize"
VK_TOKEN_URL = "https://id.vk.ru/oauth2/auth"
VK_USER_INFO_URL = "https://id.vk.ru/oauth2/user_info"
VK_TRANSACTION_TTL = 600
FRONTEND_URL = "https://forest-fair.ru/"
_COOKIE_PREFIX = "ff_vk_"


def validate_vk_redirect_uri(value: str) -> str:
    parsed = urlsplit(value)
    if (parsed.scheme != "https" or parsed.hostname != "api.forest-fair.ru"
            or parsed.path != VK_CALLBACK_PATH or parsed.query or parsed.fragment
            or parsed.username or parsed.password or parsed.port not in (None, 443)):
        raise ValueError("invalid VK ID redirect URI")
    return value


def _cookie_name(state: str) -> str:
    return _COOKIE_PREFIX + hashlib.sha256(state.encode()).hexdigest()[:24]


def _headers(request: web.Request) -> dict[str, str]:
    helper = request.app.get("cors_headers")
    return {**(helper(request) if callable(helper) else {}),
            "Cache-Control": "no-store", "Pragma": "no-cache"}


def _frontend_error(error: str) -> web.HTTPFound:
    return web.HTTPFound(FRONTEND_URL + "#vk_error=" + error, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


def _single(query, key: str, max_len: int) -> str | None:
    values = query.getall(key, [])
    if len(values) != 1 or not values[0] or len(values[0]) > max_len:
        return None
    return values[0]


async def handle_vk_auth_start(request: web.Request) -> web.Response:
    app = request.app
    try:
        app_id = str(app["vk_id_app_id"]).strip()
        redirect_uri = validate_vk_redirect_uri(app["vk_redirect_uri"])
        store: AuthStore = app["auth_store"]
        if not app_id.isdigit():
            raise ValueError("invalid app id")
    except (KeyError, TypeError, ValueError):
        return web.json_response({"ok": False, "error": "vk_auth_unavailable"},
                                 status=503, headers=_headers(request))

    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode("ascii")).digest()
    ).rstrip(b"=").decode("ascii")
    binding = secrets.token_urlsafe(32)
    store.create_vk_oauth_transaction(state, verifier, binding, VK_TRANSACTION_TTL)

    params = {
        "response_type": "code", "client_id": app_id, "app_id": app_id,
        "redirect_uri": redirect_uri, "state": state,
        "code_challenge": challenge, "code_challenge_method": "s256",
    }
    url = VK_AUTHORIZE_URL + "?" + urlencode(params)
    response = web.HTTPFound(url, headers=_headers(request))
    response.set_cookie(_cookie_name(state), binding, max_age=VK_TRANSACTION_TTL,
                        path=VK_CALLBACK_PATH, secure=True, httponly=True,
                        samesite="Lax")
    raise response


async def handle_vk_auth_callback(request: web.Request) -> web.Response:
    app = request.app
    state = _single(request.query, "state", 256)
    if not state or not re.fullmatch(r'[A-Za-z0-9_-]{32,256}', state):
        raise _frontend_error("invalid_callback")
    name = _cookie_name(state)
    binding = request.cookies.get(name)
    def fail(code: str):
        response = _frontend_error(code)
        response.del_cookie(name, path=VK_CALLBACK_PATH, secure=True,
                            httponly=True, samesite="Lax")
        raise response

    if not binding:
        fail("invalid_transaction")
    store: AuthStore = app["auth_store"]
    transaction = store.consume_vk_oauth_transaction(state, binding)
    if not transaction:
        fail("invalid_transaction")

    # Retired OK flows must never be treated as ordinary VK credentials.
    if binding.startswith(("l.", "o.")):
        fail("temporarily_unavailable")
    errors = request.query.getall("error", [])
    if errors:
        fail("access_denied")
    code = _single(request.query, "code", 4096)
    device_id = _single(request.query, "device_id", 256)
    if not code or not device_id or not device_id.isascii():
        fail("invalid_callback")

    try:
        redirect_uri = validate_vk_redirect_uri(app["vk_redirect_uri"])
        app_id = str(app["vk_id_app_id"]).strip()
        session = app["vk_http_session"]
        token_response = await session.post(
            VK_TOKEN_URL,
            params={"grant_type": "authorization_code", "client_id": app_id,
                    "redirect_uri": redirect_uri, "code_verifier": transaction["code_verifier"],
                    "state": state, "device_id": device_id},
            data={"code": code}, timeout=ClientTimeout(total=12), allow_redirects=False,
        )
        if token_response.status != 200:
            fail("login_failed")
        tokens = await token_response.json()
        if (not isinstance(tokens, dict) or tokens.get("state") != state
                or not isinstance(tokens.get("access_token"), str)
                or not tokens["access_token"]):
            fail("login_failed")
        profile_response = await session.post(
            VK_USER_INFO_URL, params={"client_id": app_id},
            data={"access_token": tokens["access_token"]},
            timeout=ClientTimeout(total=12), allow_redirects=False,
        )
        if profile_response.status != 200:
            fail("login_failed")
        profile = await profile_response.json()
        user = profile.get("user") if isinstance(profile, dict) else None
        vk_id = user.get("user_id") if isinstance(user, dict) else None
        if not isinstance(vk_id, (str, int)) or not str(vk_id).isdigit() or int(vk_id) <= 0:
            fail("login_failed")
        user_id, _ = store.get_or_create_user_for_identity("vk", str(vk_id))
        if isinstance(user, dict):
            vk_first = user.get("first_name")
            vk_last = user.get("last_name")
            vk_name_parts = [p for p in (vk_first, vk_last) if isinstance(p, str) and p.strip()]
            vk_display_name = " ".join(vk_name_parts) if vk_name_parts else None
            vk_avatar = user.get("avatar")
            if not isinstance(vk_avatar, str):
                vk_avatar = None
            if vk_display_name or vk_avatar:
                store.save_user_profile(user_id, display_name=vk_display_name, avatar_url=vk_avatar)
        ticket = store.create_login_ticket(user_id)
        response = web.Response(
            status=302, headers={"Location": FRONTEND_URL + "#vk_ticket=" + ticket, "Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
        )
        response.del_cookie(name, path=VK_CALLBACK_PATH, secure=True,
                            httponly=True, samesite="Lax")
        return response
    except IdentityAlreadyLinked:
        fail("identity_conflict")
    except InactiveUser:
        fail("account_unavailable")
    except web.HTTPException:
        raise
    except (ClientError, TimeoutError, ValueError, KeyError, TypeError):
        logging.warning("VK OAuth callback failed validation or provider request.")
        fail("login_failed")
    except Exception as exc:
        logging.error("VK OAuth callback error (%s).", type(exc).__name__)
        fail("temporarily_unavailable")
