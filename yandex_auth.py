"""Yandex ID authorization-code + PKCE, with explicit account linking."""
from __future__ import annotations

import base64
import hashlib
import logging
import re
import secrets
import time
from urllib.parse import urlencode

from aiohttp import BasicAuth, ClientError, ClientTimeout, web
from auth_api import get_authenticated_session, validate_csrf_token, generate_csrf_token, set_session_cookie
from auth_store import IdentityAlreadyLinked, InactiveUser

CALLBACK_PATH = "/api/auth/yandex/callback"
EXCHANGE_PATH = "/api/auth/yandex/exchange"
REDIRECT_URI = "https://api.forest-fair.ru" + CALLBACK_PATH
FRONTEND = "https://forest-fair.ru/"
AUTHORIZE = "https://oauth.yandex.ru/authorize"
TOKEN = "https://oauth.yandex.ru/token"
INFO = "https://login.yandex.ru/info"
TTL = 600
REAUTH_AGE = 900
SCOPE = "login:info"


def cookie_name(state):
    return "ff_ya_" + hashlib.sha256(state.encode("ascii")).hexdigest()[:24]


def _config(app):
    client_id = app.get("yandex_client_id", "")
    redirect = app.get("yandex_redirect_uri", REDIRECT_URI)
    secret = app.get("yandex_client_secret", "")
    if (app.get("yandex_login_enabled") is not True
            or not isinstance(client_id, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", client_id)
            or redirect != REDIRECT_URI or not isinstance(secret, str)):
        return None
    # Owner-only release gate; public activation requires separate reviewed change.
    raw = app.get("yandex_login_until", "")
    if not isinstance(raw, str) or not re.fullmatch(r"[0-9]{10}", raw):
        return None
    deadline = int(raw)
    remaining = deadline - time.time()
    if not 0 < remaining <= 1205:
        return None
    return client_id, redirect, secret, deadline


def _headers(request):
    helper = request.app.get("cors_headers")
    return {**(helper(request) if callable(helper) else {}),
            "Cache-Control": "no-store", "Pragma": "no-cache",
            "Referrer-Policy": "no-referrer"}


def _json(request, status, **data):
    return web.json_response(data, status=status, headers=_headers(request))


def _redirect(fragment, name=None):
    response = web.HTTPFound(FRONTEND + "#" + fragment,
                             headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
    if name:
        response.del_cookie(name, path=CALLBACK_PATH, secure=True, httponly=True, samesite="Lax")
    return response


def _single(query, key, limit):
    values = query.getall(key, [])
    return values[0] if len(values) == 1 and 0 < len(values[0]) <= limit else None


def _recent_session(request, store):
    session, method = get_authenticated_session(request, store)
    if (method == "cookie" and session and
            0 <= time.time() - session["created_at"] <= REAUTH_AGE):
        return session
    return None


def ticket_cookie_name(ticket):
    return "__Host-ff-ya-" + hashlib.sha256(ticket.encode("ascii")).hexdigest()[:24]


async def handle_yandex_exchange(request):
    config = _config(request.app)
    if not config:
        return _json(request, 503, ok=False, error="yandex_auth_unavailable")
    if (request.headers.get("Origin") != FRONTEND.rstrip("/")
            or request.headers.get("Authorization")
            or get_authenticated_session(request, request.app["auth_store"])[0]):
        return _json(request, 403, ok=False, error="identity_conflict")
    if request.content_length is not None and request.content_length > 4096:
        return _json(request, 400, ok=False, error="invalid_request")
    try:
        data = await request.json()
        ticket = data.get("ticket") if isinstance(data, dict) else None
        if not isinstance(ticket, str) or not re.fullmatch(r"ya\.[A-Za-z0-9_-]{43}", ticket):
            return _json(request, 400, ok=False, error="invalid_request")
        name = ticket_cookie_name(ticket)
        binding = request.cookies.get(name, "")
        store = request.app["auth_store"]
        session = store.consume_login_ticket_and_create_session(
            ticket, browser_binding=binding, window_deadline=config[3],
            device_label=request.headers.get("User-Agent", "")[:200] or None)
        if not session:
            return _json(request, 401, ok=False, error="invalid_or_expired_login_ticket")
        session_id, token, expires_at = session
        active = store.get_session(token)
        if not active:
            return _json(request, 401, ok=False, error="invalid_or_expired_login_ticket")
        response = _json(request, 200, ok=True, expires_at=expires_at,
                         user=store.get_user_profile(active["user_id"]),
                         session_id=session_id, csrf_token=generate_csrf_token(active["token_hash"]))
        set_session_cookie(response, token, expires_at - int(time.time()))
        response.del_cookie(name, path="/", secure=True, httponly=True, samesite="Lax")
        return response
    except (ValueError, UnicodeDecodeError, TypeError):
        return _json(request, 400, ok=False, error="invalid_request")
    except Exception as exc:
        logging.error("Yandex ticket exchange failed (%s).", type(exc).__name__)
        return _json(request, 503, ok=False, error="temporarily_unavailable")


async def handle_yandex_status(request):
    return _json(request, 200, ok=True, enabled=_config(request.app) is not None)


async def handle_yandex_start(request):
    return await _start(request, link=False)


async def handle_yandex_link(request):
    return await _start(request, link=True)


async def _start(request, *, link):
    config = _config(request.app)
    if not config:
        return _json(request, 503, ok=False, error="yandex_auth_unavailable")
    client_id, redirect, _, deadline = config
    store = request.app["auth_store"]
    if link:
        session = _recent_session(request, store)
        if (request.headers.get("Origin") != FRONTEND.rstrip("/") or not session
                or not validate_csrf_token(request, session)):
            return _json(request, 403, ok=False, error="yandex_reauth_required")
    elif request.headers.get("Authorization") or get_authenticated_session(request, store)[0]:
        return _json(request, 409, ok=False, error="already_signed_in")
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(64)
    binding = ("l." if link else "n.") + secrets.token_urlsafe(32)
    if link:
        binding += "." + str(session["session_id"])
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).decode("ascii").rstrip("=")
    store.create_yandex_oauth_transaction(state, verifier, binding, TTL)
    params = {"response_type": "code", "client_id": client_id,
              "redirect_uri": redirect, "state": state, "scope": SCOPE,
              "code_challenge": challenge, "code_challenge_method": "S256"}
    if link:
        params["force_confirm"] = "yes"
    url = AUTHORIZE + "?" + urlencode(params)
    response = (_json(request, 200, ok=True, url=url) if link else
                web.HTTPFound(url, headers=_headers(request)))
    response.set_cookie(cookie_name(state), binding, max_age=min(TTL, max(1, int(deadline-time.time()))),
                        path=CALLBACK_PATH, secure=True, httponly=True, samesite="Lax")
    return response


async def handle_yandex_callback(request):
    state = _single(request.query, "state", 256)
    if not state or not re.fullmatch(r"[A-Za-z0-9_-]{32,256}", state):
        return _redirect("yandex_error=invalid_callback")
    name = cookie_name(state)
    def fail(code):
        raise _redirect("yandex_error=" + code, name)
    store = request.app["auth_store"]
    binding = request.cookies.get(name, "")
    if not re.fullmatch(r"(?:n\.[A-Za-z0-9_-]{43}|l\.[A-Za-z0-9_-]{43}\.[0-9]{1,20})", binding):
        fail("invalid_transaction")
    tx = store.consume_yandex_oauth_transaction(state, binding)
    if not tx:
        fail("invalid_transaction")
    config = _config(request.app)
    if not config:
        fail("temporarily_unavailable")
    client_id, _, secret, deadline = config
    link = binding.startswith("l.")
    def check_session():
        if link:
            session = _recent_session(request, store)
            if not session or str(session["session_id"]) != binding.rsplit(".", 1)[-1]:
                fail("invalid_transaction")
            return session
        if get_authenticated_session(request, store)[0]:
            fail("identity_conflict")
        return None
    check_session()
    if request.query.getall("error", []):
        fail("access_denied")
    code = _single(request.query, "code", 4096)
    if not code or not code.isascii() or any(c.isspace() for c in code):
        fail("invalid_callback")
    try:
        http = request.app["yandex_http_session"]
        data = {"grant_type": "authorization_code", "code": code,
                "code_verifier": tx["code_verifier"]}
        auth = BasicAuth(client_id, secret) if secret else None
        if auth is None:
            data["client_id"] = client_id
        response = await http.post(TOKEN, data=data, auth=auth, timeout=ClientTimeout(total=12),
                                   allow_redirects=False)
        async with response:
            if response.status != 200:
                fail("login_failed")
            tokens = await response.json()
        token = tokens.get("access_token") if isinstance(tokens, dict) else None
        if (not isinstance(token, str) or not 1 <= len(token) <= 8192
                or not token.isascii() or any(c.isspace() for c in token)
                or str(tokens.get("token_type", "")).lower() != "bearer"):
            fail("login_failed")
        response = await http.get(INFO, params={"format": "json"},
                                  headers={"Authorization": "OAuth " + token},
                                  timeout=ClientTimeout(total=12), allow_redirects=False)
        async with response:
            if response.status != 200:
                fail("login_failed")
            profile = await response.json()
        psuid = profile.get("psuid") if isinstance(profile, dict) else None
        if (not isinstance(psuid, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,150}", psuid)
                or profile.get("client_id") != client_id or len(client_id)+1+len(psuid) > 255):
            fail("login_failed")
        identity = client_id + ":" + psuid
        if _config(request.app) != config:
            fail("temporarily_unavailable")
        deadline = min(deadline, tx["expires_at"])
        if time.time() >= deadline:
            fail("temporarily_unavailable")
        current_session = check_session()
        if link:
            store.link_identity(current_session["user_id"], "yandex", identity,
                                session_id=current_session["session_id"], not_after=deadline,
                                max_session_age=REAUTH_AGE)
            # Do not issue a replacement session or trigger a new cart merge.
            return _redirect("yandex_linked=1", name)
        user_id, created = store.get_or_create_user_for_identity("yandex", identity, not_after=deadline)
        if created:
            display = profile.get("display_name")
            if isinstance(display, str) and 0 < len(display.strip()) <= 120:
                store.save_user_profile(user_id, display_name=display.strip())
        if _config(request.app) != config:
            fail("temporarily_unavailable")
        browser_binding = secrets.token_urlsafe(32)
        ticket = store.create_login_ticket(user_id, expires_not_after=deadline, provider="yandex",
                                           browser_binding=browser_binding, session_not_after=config[3])
        response = _redirect("yandex_ticket=" + ticket, name)
        response.set_cookie(ticket_cookie_name(ticket), browser_binding, path="/",
                            max_age=min(180, max(1, int(deadline-time.time()))),
                            secure=True, httponly=True, samesite="Lax")
        return response
    except IdentityAlreadyLinked:
        fail("identity_conflict")
    except InactiveUser:
        fail("account_unavailable")
    except web.HTTPException:
        raise
    except (ClientError, TimeoutError, ValueError, KeyError, TypeError):
        logging.warning("Yandex OAuth validation or provider request failed.")
        fail("login_failed")
    except Exception as exc:
        logging.error("Yandex OAuth callback failed (%s).", type(exc).__name__)
        fail("temporarily_unavailable")
