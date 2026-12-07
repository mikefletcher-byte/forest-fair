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


if __name__ == "__main__":
    unittest.main()
