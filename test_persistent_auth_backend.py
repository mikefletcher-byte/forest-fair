"""Integration tests for persistent cookie auth, CSRF protection, and visual profile backend."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase

import bot
from auth_api import (
    SESSION_COOKIE_NAME,
    generate_csrf_token,
    get_authenticated_session,
    set_session_cookie,
    validate_csrf_token,
)
from auth_store import AuthStore


class PersistentAuthBackendTests(AioHTTPTestCase):
    async def get_application(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        db_path = Path(self.temp_dir.name) / "test_auth.db"
        self.auth_store = AuthStore(db_path)
        self.auth_store.initialize()

        app = web.Application()
        app["auth_store"] = self.auth_store
        app["cors_headers"] = bot.cors_headers
        app["order_catalog"] = {
            "chaga_raw": {"title": "Чага", "basePrice": 300, "baseGrams": 100, "minGrams": 50, "available": True, "variants": {}},
        }

        app.router.add_route("OPTIONS", "/api/auth/me", bot.handle_options)
        app.router.add_get("/api/auth/me", bot.handle_auth_me)
        app.router.add_route("OPTIONS", "/api/auth/logout", bot.handle_options)
        app.router.add_post("/api/auth/logout", bot.handle_auth_logout)
        app.router.add_route("OPTIONS", "/api/cart", bot.handle_options)
        app.router.add_get("/api/cart", bot.handle_cart)
        app.router.add_post("/api/cart", bot.handle_cart)
        app.router.add_route("OPTIONS", "/api/orders", bot.handle_options)
        app.router.add_get("/api/orders", bot.handle_get_orders)
        return app

    def tearDown(self):
        super().tearDown()
        self.temp_dir.cleanup()

    def create_user_and_session(self, display_name="Тестовый Покупатель"):
        user_id, _ = self.auth_store.get_or_create_user_for_identity("telegram", "112233")
        self.auth_store.save_user_profile(
            user_id, display_name=display_name, avatar_url="https://cdn.example.com/pic.jpg"
        )
        session_id, token, expires_at = self.auth_store.create_session(user_id)
        session_info = self.auth_store.get_session(token)
        csrf_token = generate_csrf_token(session_info["token_hash"]) if session_info else ""
        return user_id, token, csrf_token

    async def test_auth_me_via_bearer(self):
        user_id, token, _csrf = self.create_user_and_session("Иван")
        resp = await self.client.get(
            "/api/auth/me",
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(resp.status, 200)
        data = await resp.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["user"]["user_id"], user_id)
        self.assertEqual(data["user"]["display_name"], "Иван")
        self.assertEqual(data["user"]["avatar_url"], "https://cdn.example.com/pic.jpg")
        self.assertTrue(bool(data.get("csrf_token")))

    async def test_auth_me_via_cookie(self):
        user_id, token, _csrf = self.create_user_and_session("Ольга")
        resp = await self.client.get(
            "/api/auth/me",
            cookies={SESSION_COOKIE_NAME: token},
        )
        self.assertEqual(resp.status, 200)
        data = await resp.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["user"]["user_id"], user_id)
        self.assertEqual(data["user"]["display_name"], "Ольга")
        self.assertTrue(bool(data.get("csrf_token")))

    async def test_cookie_post_cart_requires_valid_csrf(self):
        _user_id, token, csrf = self.create_user_and_session()

        get_resp = await self.client.get("/api/cart", cookies={SESSION_COOKIE_NAME: token})
        self.assertEqual(get_resp.status, 200)
        rev = (await get_resp.json())["cart"]["revision"]

        # POST without CSRF token -> 403 csrf_detected
        resp = await self.client.post(
            "/api/cart",
            json={"revision": rev, "clear": True},
            cookies={SESSION_COOKIE_NAME: token},
        )
        self.assertEqual(resp.status, 403)
        data = await resp.json()
        self.assertFalse(data["ok"])
        self.assertEqual(data["error"], "csrf_detected")

        # POST with wrong CSRF token -> 403 csrf_detected
        resp = await self.client.post(
            "/api/cart",
            json={"revision": rev, "clear": True},
            headers={"X-CSRF-Token": "invalid_csrf_token"},
            cookies={SESSION_COOKIE_NAME: token},
        )
        self.assertEqual(resp.status, 403)
        data = await resp.json()
        self.assertFalse(data["ok"])
        self.assertEqual(data["error"], "csrf_detected")

        # POST with valid CSRF token -> 200 ok
        resp = await self.client.post(
            "/api/cart",
            json={"revision": rev, "clear": True},
            headers={"X-CSRF-Token": csrf},
            cookies={SESSION_COOKIE_NAME: token},
        )
        self.assertEqual(resp.status, 200)
        data = await resp.json()
        self.assertTrue(data["ok"])

    async def test_bearer_post_cart_does_not_require_csrf(self):
        _user_id, token, _csrf = self.create_user_and_session()

        get_resp = await self.client.get(
            "/api/cart",
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(get_resp.status, 200)
        rev = (await get_resp.json())["cart"]["revision"]

        resp = await self.client.post(
            "/api/cart",
            json={"revision": rev, "clear": True},
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(resp.status, 200)
        data = await resp.json()
        self.assertTrue(data["ok"])

    async def test_cookie_logout_requires_csrf_and_clears_cookie(self):
        _user_id, token, csrf = self.create_user_and_session()

        # Logout without CSRF -> 403
        resp = await self.client.post(
            "/api/auth/logout",
            cookies={SESSION_COOKIE_NAME: token},
        )
        self.assertEqual(resp.status, 403)

        # Logout with CSRF -> 200 and cookie cleared
        resp = await self.client.post(
            "/api/auth/logout",
            headers={"X-CSRF-Token": csrf},
            cookies={SESSION_COOKIE_NAME: token},
        )
        self.assertEqual(resp.status, 200)
        data = await resp.json()
        self.assertTrue(data["ok"])

        # Session should now be revoked in DB
        self.assertIsNone(self.auth_store.get_session(token))

    async def test_cors_credentials_for_allowed_origin(self):
        _user_id, token, _csrf = self.create_user_and_session()
        resp = await self.client.get(
            "/api/auth/me",
            headers={
                "Authorization": f"Bearer {token}",
                "Origin": "https://forest-fair.ru",
            },
        )
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.headers.get("Access-Control-Allow-Origin"), "https://forest-fair.ru")
        self.assertEqual(resp.headers.get("Access-Control-Allow-Credentials"), "true")

    async def test_cors_credentials_for_github_pages_origin(self):
        _user_id, token, _csrf = self.create_user_and_session()
        resp = await self.client.get(
            "/api/auth/me",
            headers={
                "Authorization": f"Bearer {token}",
                "Origin": "https://mikefletcher-byte.github.io",
            },
        )
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.headers.get("Access-Control-Allow-Origin"), "https://mikefletcher-byte.github.io")
        self.assertEqual(resp.headers.get("Access-Control-Allow-Credentials"), "true")

    async def test_cors_options_preflight_allows_csrf_header(self):
        resp = await self.client.options(
            "/api/auth/me",
            headers={
                "Origin": "https://mikefletcher-byte.github.io",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "Content-Type, X-CSRF-Token",
            },
        )
        self.assertEqual(resp.status, 200)
        allow_headers = resp.headers.get("Access-Control-Allow-Headers", "")
        self.assertIn("X-CSRF-Token", allow_headers)
        self.assertEqual(resp.headers.get("Access-Control-Allow-Credentials"), "true")

    def test_storefront_auth_client_no_token_storage(self):
        content = Path("auth-client.js").read_text(encoding="utf-8")
        self.assertIn("sessionStorage.removeItem(TOKEN_KEY)", content)
        self.assertNotIn("sessionStorage.setItem(TOKEN_KEY", content)
        self.assertIn("credentials: \"include\"", content)

    def test_storefront_avatar_https_validation(self):
        content = Path("index.htm").read_text(encoding="utf-8")
        self.assertIn("function isSafeHttpsAvatarUrl(url)", content)
        self.assertIn('parsed.protocol === "https:"', content)
        self.assertNotIn('avatarUrl.startsWith("http://")', content)

    def test_cookie_lifetime_never_exceeds_remaining_session(self):
        class RecordingResponse:
            def __init__(self):
                self.cookie = None
            def set_cookie(self, name, value, **kwargs):
                self.cookie = (name, value, kwargs)

        def check(remaining, expected):
            resp = RecordingResponse()
            set_session_cookie(resp, "test-token", remaining)
            self.assertIsNotNone(resp.cookie)
            assert resp.cookie is not None
            self.assertEqual(resp.cookie[0], SESSION_COOKIE_NAME)
            self.assertEqual(resp.cookie[1], "test-token")
            self.assertEqual(resp.cookie[2]["max_age"], expected)
            self.assertTrue(resp.cookie[2]["secure"])
            self.assertTrue(resp.cookie[2]["httponly"])
            self.assertEqual(resp.cookie[2]["samesite"], "Lax")

        check(15, 15)
        check(1, 1)
        check(0, 0)
        check(-10, 0)
        check(3600, 3600)

        # Default 30 days
        default_resp = RecordingResponse()
        set_session_cookie(default_resp, "test-token")
        self.assertIsNotNone(default_resp.cookie)
        assert default_resp.cookie is not None
        self.assertEqual(default_resp.cookie[2]["max_age"], 30 * 24 * 60 * 60)


if __name__ == "__main__":
    unittest.main()
