"""Small, framework-independent helpers for authenticated API requests."""

from __future__ import annotations

import hashlib
import hmac
from typing import Any

from auth_store import AuthStore

SESSION_COOKIE_NAME = "forestfair_session"
DEFAULT_CSRF_SECRET = "forestfair_csrf_default_secret_key"


from aiohttp.abc import AbstractAccessLogger


class QuerylessAccessLogger(AbstractAccessLogger):
    """Do not record OAuth authorization codes, state or query parameters."""
    def log(self, request, response, time):
        resource = request.match_info.route.resource
        route = resource.canonical if resource is not None else "<unmatched>"
        self.logger.info("HTTP %s %s %s %.0fms", request.method, route, response.status, time * 1000)


def get_bearer_session(auth_store: AuthStore, authorization: str | None):
    """Return an active session for a strict Bearer header, otherwise None."""
    if not isinstance(authorization, str):
        return None
    scheme, separator, token = authorization.partition(" ")
    if not separator or scheme.casefold() != "bearer":
        return None
    token = token.strip()
    if not token or any(ch.isspace() for ch in token):
        return None
    return auth_store.get_session(token)


def generate_csrf_token(token_hash: str, secret: str = DEFAULT_CSRF_SECRET) -> str:
    """Derive deterministic CSRF token from session token hash and application secret."""
    if not token_hash:
        return ""
    return hmac.new(
        secret.encode("utf-8"),
        token_hash.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def validate_csrf_token(request: Any, session: dict[str, Any], secret: str = DEFAULT_CSRF_SECRET) -> bool:
    """Verify that state-changing request contains valid X-CSRF-Token header."""
    received = request.headers.get("X-CSRF-Token", "").strip() if hasattr(request, "headers") else ""
    if not received:
        return False
    token_hash = str(session.get("token_hash") or "")
    if not token_hash:
        return False
    expected = generate_csrf_token(token_hash, secret)
    return hmac.compare_digest(received, expected)


def get_authenticated_session(
    request: Any, auth_store: AuthStore
) -> tuple[dict[str, Any] | None, str | None]:
    """Authenticate request via Bearer header or host-only session cookie.

    Returns (session, auth_method) where auth_method is 'bearer' or 'cookie'.
    """
    auth_header = request.headers.get("Authorization") if hasattr(request, "headers") else None
    if auth_header:
        session = get_bearer_session(auth_store, auth_header)
        if session:
            return session, "bearer"
        return None, None

    cookies = getattr(request, "cookies", None)
    cookie_token = cookies.get(SESSION_COOKIE_NAME) if cookies is not None else None
    if cookie_token and isinstance(cookie_token, str):
        token = cookie_token.strip()
        if token and not any(ch.isspace() for ch in token):
            session = auth_store.get_session(token)
            if session:
                return session, "cookie"

    return None, None


def set_session_cookie(
    response: Any, token: str, max_age: int = 30 * 24 * 60 * 60
) -> None:
    """Set API-host-only, Secure, HttpOnly, SameSite=Lax session cookie."""
    if hasattr(response, "set_cookie"):
        response.set_cookie(
            SESSION_COOKIE_NAME,
            token,
            max_age=max(0, int(max_age)),
            path="/",
            secure=True,
            httponly=True,
            samesite="Lax",
        )


def delete_session_cookie(response: Any) -> None:
    """Clear API-host-only session cookie."""
    if hasattr(response, "del_cookie"):
        response.del_cookie(
            SESSION_COOKIE_NAME,
            path="/",
            secure=True,
            httponly=True,
            samesite="Lax",
        )



def attach_order_owner(data: dict, user_id: int) -> dict:
    """Copy client order data and overwrite ownership with the authenticated user."""
    if not isinstance(data, dict):
        raise ValueError("order payload must be an object")
    owned = dict(data)
    owned["user_id"] = int(user_id)
    return owned


def list_orders_for_user(orders: dict, user_id: int, limit: int = 15) -> list[dict]:
    """Return only explicitly owned orders, newest first; legacy orders stay hidden."""
    if not isinstance(orders, dict):
        return []
    owner_id = str(int(user_id))
    max_items = max(0, int(limit))
    if max_items == 0:
        return []
    visible = []
    for record in reversed(list(orders.values())):
        if not isinstance(record, dict):
            continue
        if str(record.get("user_id", "")) == owner_id:
            visible.append(record)
            if len(visible) >= max_items:
                break
    return visible
