"""HTTP handlers for Forest Fair email one-time-code sign-in."""

from __future__ import annotations

import asyncio
import json
import logging
import time

from aiohttp import web

from auth_api import generate_csrf_token, set_session_cookie
from auth_email import EmailCodeRateLimited
from auth_store import AuthStore, InactiveUser
from email_smtp import send_email_code


def _response(request: web.Request, payload: dict, status: int = 200) -> web.Response:
    return web.json_response(
        payload,
        status=status,
        headers={
            **request.app["cors_headers"](request),
            "Cache-Control": "no-store",
        },
    )


async def handle_email_code_request(request: web.Request) -> web.Response:
    service = request.app.get("email_code_service")
    if service is None:
        return _response(
            request, {"ok": False, "error": "email_auth_unavailable"}, 503
        )

    try:
        payload = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
        return _response(request, {"ok": False, "error": "invalid_request"}, 400)
    if not isinstance(payload, dict) or not isinstance(payload.get("email"), str):
        return _response(request, {"ok": False, "error": "invalid_email"}, 400)

    email = payload["email"]
    try:
        code = service.create_code(email, purpose="login")
    except EmailCodeRateLimited as exc:
        return _response(
            request,
            {
                "ok": False,
                "error": "email_code_rate_limited",
                "retry_after": exc.retry_after,
            },
            429,
        )
    except ValueError:
        return _response(request, {"ok": False, "error": "invalid_email"}, 400)

    sender = request.app.get("email_sender", send_email_code)
    try:
        await asyncio.to_thread(sender, email, code)
    except Exception as exc:
        # Do not log recipient, SMTP response text, username, or password.
        logging.warning("Email OTP delivery failed (%s)", type(exc).__name__)
        service.invalidate_code(email, purpose="login")
        return _response(
            request, {"ok": False, "error": "email_delivery_unavailable"}, 503
        )

    return _response(
        request,
        {
            "ok": True,
            "message": "Письмо отправлено. Проверьте входящие.",
            "retry_after": service.resend_cooldown_seconds,
        },
    )


async def handle_email_code_verify(request: web.Request) -> web.Response:
    service = request.app.get("email_code_service")
    if service is None:
        return _response(
            request, {"ok": False, "error": "email_auth_unavailable"}, 503
        )

    try:
        payload = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
        return _response(request, {"ok": False, "error": "invalid_request"}, 400)
    if (
        not isinstance(payload, dict)
        or not isinstance(payload.get("email"), str)
        or not isinstance(payload.get("code"), str)
    ):
        return _response(request, {"ok": False, "error": "invalid_request"}, 400)

    try:
        email = service.normalize_email(payload["email"])
    except ValueError:
        return _response(request, {"ok": False, "error": "invalid_email"}, 400)

    auth_store: AuthStore = request.app["auth_store"]
    user_agent = request.headers.get("User-Agent", "")[:200] or None

    try:
        valid, session = service.verify_code_with_transaction(
            email,
            payload["code"],
            lambda conn: auth_store.create_email_login_session_in_transaction(
                conn, email, device_label=user_agent
            ),
            purpose="login",
        )
    except InactiveUser:
        return _response(request, {"ok": False, "error": "account_unavailable"}, 403)
    except Exception as exc:
        # The OTP and auth writes roll back together, so the user can retry.
        logging.warning("Email OTP sign-in failed (%s)", type(exc).__name__)
        return _response(
            request, {"ok": False, "error": "email_auth_unavailable"}, 503
        )

    if not valid:
        return _response(
            request,
            {
                "ok": False,
                "error": "email_code_invalid_or_expired",
                "message": "Код неверный или срок его действия истёк.",
            },
            400,
        )

    user_id, created, session_id, token, expires_at = session
    auth_store: AuthStore = request.app["auth_store"]
    active_session = auth_store.get_session(token)
    profile = auth_store.get_user_profile(user_id)
    csrf_token = generate_csrf_token(active_session.get("token_hash", "")) if active_session else ""
    resp = _response(
        request,
        {
            "ok": True,
            "token": token,
            "expires_at": expires_at,
            "user": profile,
            "account_created": created,
            "session_id": session_id,
            "csrf_token": csrf_token,
        },
    )
    set_session_cookie(resp, token, expires_at - int(time.time()))
    return resp


def register_email_auth_routes(app: web.Application) -> None:
    app.router.add_route("OPTIONS", "/api/auth/email/request", _options)
    app.router.add_post("/api/auth/email/request", handle_email_code_request)
    app.router.add_route("OPTIONS", "/api/auth/email/verify", _options)
    app.router.add_post("/api/auth/email/verify", handle_email_code_verify)


async def _options(request: web.Request) -> web.Response:
    return web.Response(status=200, headers=request.app["cors_headers"](request))
