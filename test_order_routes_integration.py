"""HTTP integration tests for the authenticated order endpoints."""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import bot
from auth_store import AuthStore
from cart import Cart


class OrderRouteIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        root = Path(self.temp_dir.name)
        self.store = AuthStore(root / "auth.sqlite3")
        self.store.initialize()

        self.user_a, _ = self.store.get_or_create_user_for_identity("telegram", "1001")
        self.user_b, _ = self.store.get_or_create_user_for_identity("telegram", "1002")
        self.session_a_id, self.token_a, _ = self.store.create_session(self.user_a)
        self.session_b_id, self.token_b, _ = self.store.create_session(self.user_b)

        self.orders_path = root / "orders.json"
        self.patches = [
            patch.object(bot, "ORDERS_FILE", str(self.orders_path)),
            patch.object(bot, "FILE_LOCK", asyncio.Lock()),
            patch.object(bot, "send_manager_alerts", new_callable=AsyncMock),
            patch.object(bot, "get_manager_order_kb", return_value=None),
        ]
        for item in self.patches:
            item.start()
        self.manager_alert = bot.send_manager_alerts

        app = web.Application(client_max_size=16_384)
        app["auth_store"] = self.store
        self.catalog = bot.load_catalog()
        app["order_catalog"] = self.catalog
        app["bot"] = object()
        app.router.add_get("/api/cart", bot.handle_cart)
        app.router.add_post("/api/cart", bot.handle_cart)
        app.router.add_post("/api/cart/merge", bot.handle_cart)
        app.router.add_post("/api/order", bot.handle_external_order)
        app.router.add_get("/api/orders", bot.handle_get_orders)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        for item in reversed(self.patches):
            item.stop()
        self.temp_dir.cleanup()

    @staticmethod
    def order_payload(user_id=None):
        payload = {
            "customer_name": "Тестовый покупатель",
            "phone": "+79990000000",
            "address": "Томск, тестовый адрес",
            "delivery": "pickup",
            "payment_method": "Наличными",
            "items": [{"title": "Тестовый товар", "grams": 50, "subtotal": 1000}],
            "total": 1000,
            "source": "HTTP integration test",
        }
        if user_id is not None:
            payload["user_id"] = user_id
        return payload

    def headers(self, token=None):
        return {"Authorization": "Bearer " + (token or self.token_a)}

    async def update_cart(self, revision=0, grams=50, token=None, product="gaba_tea"):
        return await self.client.post(
            "/api/cart", headers=self.headers(token),
            json={"revision": revision, "id": product, "grams": grams, "user_id": self.user_b},
        )

    async def get_cart(self, token=None):
        response = await self.client.get("/api/cart", headers=self.headers(token))
        self.assertEqual(response.status, 200)
        return (await response.json())["cart"]

    async def order_from(self, cart, **overrides):
        payload = self.order_payload(user_id=self.user_b)
        payload.update(revision=cart["revision"], quote=cart["quote"])
        payload.update(overrides)
        return await self.client.post("/api/order", json=payload, headers=self.headers())

    async def test_post_without_session_returns_401_and_does_not_create_order(self):
        response = await self.client.post("/api/order", json=self.order_payload())
        self.assertEqual(response.status, 401)
        self.assertFalse(self.orders_path.exists())
        self.manager_alert.assert_not_awaited()

    async def test_post_uses_authenticated_owner_and_preserves_manager_alert(self):
        self.assertEqual((await self.update_cart()).status, 200)
        cart = await self.get_cart()
        response = await self.order_from(cart, total=1, goods_total=1, delivery_cost=-500)
        self.assertEqual(response.status, 200)
        payload = await response.json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["order"]["user_id"], self.user_a)
        self.assertNotEqual(payload["order"]["user_id"], self.user_b)
        self.assertEqual(payload["order"]["total"], self.catalog["gaba_tea"]["basePrice"])
        self.assertEqual(payload["order"]["items"][0]["id"], "gaba_tea")
        self.assertEqual(payload["cart"]["items"], [])
        self.manager_alert.assert_awaited_once()
        notification = self.manager_alert.await_args.args[1]
        self.assertIn(payload["order"]["order_id"], notification)
        self.assertIn("НОВЫЙ ЗАКАЗ", notification)

        saved = json.loads(self.orders_path.read_text(encoding="utf-8"))
        self.assertEqual(saved[payload["order"]["order_id"]]["user_id"], self.user_a)

    async def test_changes_are_versioned_persistent_and_isolated(self):
        self.assertEqual((await self.client.get("/api/cart")).status, 401)
        self.assertEqual((await self.update_cart(grams=True)).status, 400)
        self.assertEqual((await self.update_cart(product="invalid")).status, 409)
        first, second = await asyncio.gather(self.update_cart(), self.update_cart(grams=70))
        self.assertEqual(sorted([first.status, second.status]), [200, 409])
        self.assertEqual((await self.get_cart(self.token_b))["items"], [])
        self.store.initialize()
        self.store.revoke_session(self.user_a, self.session_a_id)
        _, replacement_token, _ = self.store.create_session(self.user_a)
        cart = await self.get_cart(replacement_token)
        self.assertEqual(cart["revision"], 1)
        self.assertEqual((await self.update_cart(1, 150, replacement_token)).status, 200)
        self.assertEqual((await self.get_cart(replacement_token))["items"][0]["grams"], 150)
        self.assertEqual((await self.update_cart(2, 0, replacement_token)).status, 200)
        self.assertEqual((await self.get_cart(replacement_token))["items"], [])

    async def test_guest_merge_is_idempotent_and_handles_overlapping_weights(self):
        self.assertEqual((await self.update_cart(grams=200)).status, 200)
        draft = {"draft_id": str(uuid4()), "items": {"gaba_tea": 100, "puer_tea": 50}}
        for token in (self.token_a, self.token_a, self.token_b):
            result = await self.client.post("/api/cart/merge", json=draft, headers=self.headers(token))
            self.assertEqual(result.status, 200)
        cart = await self.get_cart()
        self.assertEqual(cart["revision"], 2)
        self.assertEqual({line["id"]: line["grams"] for line in cart["items"]},
                         {"gaba_tea": 200, "puer_tea": 50})
        self.assertEqual((await self.get_cart(self.token_b))["items"], [])
        result = await self.client.post("/api/cart", json={"revision": 2, "clear": True},
                                        headers=self.headers())
        self.assertEqual((await result.json())["cart"]["items"], [])
        await self.client.post("/api/cart/merge", json=draft, headers=self.headers())
        self.assertEqual((await self.get_cart())["items"], [])

    async def test_price_and_availability_conflicts_preserve_cart(self):
        await self.update_cart()
        cart = await self.get_cart()
        self.catalog["gaba_tea"]["basePrice"] += 200
        result = await self.order_from(cart)
        self.assertEqual((await result.json())["error"], "cart_price_changed")
        cart = await self.get_cart()
        self.catalog["gaba_tea"]["available"] = False
        result = await self.order_from(cart)
        self.assertEqual((await result.json())["error"], "item_unavailable")
        self.assertEqual(len((await self.get_cart())["items"]), 1)
        self.assertFalse(self.orders_path.exists())

    async def test_confirmed_chanterelle_stock_blocks_old_and_guest_cart(self):
        for sku in ("chanterelle_1", "chanterelle_2"):
            self.assertIs(self.catalog[sku]["available"], False)
            denied = await self.update_cart(product=sku, grams=1000)
            self.assertEqual(denied.status, 409)
            self.assertEqual((await denied.json())["error"], "item_unavailable")
        self.catalog["chanterelle_1"]["available"] = True
        self.assertEqual((await self.update_cart(product="chanterelle_1", grams=1000)).status, 200)
        old = await self.get_cart()
        self.catalog["chanterelle_1"]["available"] = False
        rejected = await self.order_from(old)
        self.assertEqual((await rejected.json())["error"], "item_unavailable")
        result = await self.client.post("/api/cart/merge", json={"draft_id": str(uuid4()), "items": {"chanterelle_2": 1000}}, headers=self.headers())
        self.assertEqual(result.status, 200)
        cart = await self.get_cart()
        self.assertEqual(len(cart["items"]), 2)
        self.assertTrue(all(not row["available"] and row["subtotal"] is None for row in cart["items"]))
        rejected = await self.order_from(cart)
        self.assertEqual((await rejected.json())["error"], "item_unavailable")
        self.assertFalse(self.orders_path.exists())
        self.assertEqual(self.manager_alert.await_count, 0)
        result = await self.update_cart(revision=cart["revision"], product="chanterelle_1", grams=0)
        self.assertEqual(result.status, 200)

    async def test_write_failure_keeps_cart_and_retry_creates_one_order(self):
        await self.update_cart()
        cart = await self.get_cart()
        with patch.object(bot, "write_orders", side_effect=OSError("test I/O failure")):
            with self.assertLogs(level="ERROR"):
                self.assertEqual((await self.order_from(cart)).status, 500)
        self.assertEqual(await self.get_cart(), cart)
        first, second = await asyncio.gather(self.order_from(cart), self.order_from(cart))
        self.assertEqual([first.status, second.status], [200, 200])
        self.assertEqual((await first.json())["order"], (await second.json())["order"])
        self.assertEqual(len(json.loads(self.orders_path.read_text(encoding="utf-8"))), 1)
        self.manager_alert.assert_awaited_once()

    async def test_recovers_cart_if_order_was_written_before_cart_commit(self):
        await self.update_cart()
        cart = await self.get_cart()
        # Simulate interruption just after the durable order write.
        with patch.object(Cart, "save", side_effect=OSError("test commit interruption")):
            with self.assertLogs(level="ERROR"):
                result = await self.order_from(cart)
        self.assertEqual(result.status, 500)
        self.assertEqual((await self.get_cart())["items"], [])
        result = await self.order_from(cart)
        self.assertEqual(result.status, 200)
        self.assertEqual(len(json.loads(self.orders_path.read_text(encoding="utf-8"))), 1)

    async def test_get_requires_session_and_ignores_phone_or_ids_query(self):
        self.orders_path.write_text(
            json.dumps(
                {
                    "101": {"order_id": "101", "user_id": self.user_a, "phone": "+7001"},
                    "102": {"order_id": "102", "user_id": self.user_b, "phone": "+7002"},
                    "103": {"order_id": "103", "phone": "+7001"},
                }
            ),
            encoding="utf-8",
        )

        unauthorized = await self.client.get("/api/orders?phone=%2B7002&ids=102")
        self.assertEqual(unauthorized.status, 401)

        response = await self.client.get(
            "/api/orders?phone=%2B7002&ids=102",
            headers={"Authorization": "Bearer " + self.token_a},
        )
        self.assertEqual(response.status, 200)
        payload = await response.json()
        self.assertTrue(payload["ok"])
        self.assertEqual([order["order_id"] for order in payload["orders"]], ["101"])

    async def test_revoked_session_cannot_create_or_read_orders(self):
        self.store.revoke_session(self.user_a, self.session_a_id)

        post_response = await self.client.post(
            "/api/order",
            json=self.order_payload(),
            headers={"Authorization": "Bearer " + self.token_a},
        )
        get_response = await self.client.get(
            "/api/orders",
            headers={"Authorization": "Bearer " + self.token_a},
        )

        self.assertEqual(post_response.status, 401)
        self.assertEqual(get_response.status, 401)
        self.assertFalse(self.orders_path.exists())
        self.manager_alert.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
