"""Integration tests for the email OTP HTTP endpoints."""

import tempfile
import unittest
from pathlib import Path

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from auth_api import get_bearer_session
from auth_email import EmailCodeService
from email_auth_api import register_email_auth_routes
from auth_store import AuthStore


class FakeClock:
    def __init__(self):
        self.now = 1_800_000_000

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class EmailAuthApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "auth.sqlite3"
        self.store = AuthStore(self.db_path)
        self.store.initialize()
        self.clock = FakeClock()
        self.service = EmailCodeService(
            self.db_path,
            pepper="email-api-test-pepper-at-least-32-bytes",
            code_ttl_seconds=600,
            resend_cooldown_seconds=60,
            max_attempts=5,
            clock=self.clock,
        )
        self.delivered = []

        def capture_email(email, code):
            self.delivered.append((email, code))

        app = web.Application(client_max_size=16_384)
        app["auth_store"] = self.store
        app["email_code_service"] = self.service
        app["email_sender"] = capture_email
        app["cors_headers"] = lambda _request: {}
        register_email_auth_routes(app)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.temp_dir.cleanup()

    async def request_code(self, email="Person@Example.com"):
        return await self.client.post(
            "/api/auth/email/request", json={"email": email}
        )

    async def verify_code(self, email, code):
        return await self.client.post(
            "/api/auth/email/verify", json={"email": email, "code": code}
        )

    async def test_any_valid_address_gets_same_generic_response(self):
        first = await self.request_code("first@example.com")
        second = await self.request_code("person@another.test")
        self.assertEqual(first.status, 200)
        self.assertEqual(second.status, 200)
        self.assertEqual((await first.json())["message"], (await second.json())["message"])
        self.assertEqual(
            [address for address, _ in self.delivered],
            ["first@example.com", "person@another.test"],
        )

    async def test_verified_code_creates_email_user_and_bearer_session(self):
        response = await self.request_code()
        body = await response.json()
        self.assertEqual(body["message"], "Письмо отправлено. Проверьте входящие.")
        self.assertEqual(body["retry_after"], 60)

        email, code = self.delivered[-1]
        login = await self.verify_code(email, code)
        self.assertEqual(login.status, 200)
        session_data = await login.json()
        self.assertTrue(session_data["ok"])
        self.assertTrue(session_data["account_created"])
        session = get_bearer_session(
            self.store, "Bearer " + session_data["token"]
        )
        self.assertEqual(session["user_id"], session_data["user"]["user_id"])

        repeated = await self.verify_code(email, code)
        self.assertEqual(repeated.status, 400)

    async def test_wrong_code_limit_and_expiry_are_generic(self):
        await self.request_code("wrong@example.com")
        email, valid_code = self.delivered[-1]
        wrong_code = "000000" if valid_code != "000000" else "000001"
        for _ in range(5):
            result = await self.verify_code(email, wrong_code)
            self.assertEqual(result.status, 400)
            self.assertEqual(
                (await result.json())["error"], "email_code_invalid_or_expired"
            )
        locked = await self.verify_code(email, valid_code)
        self.assertEqual(locked.status, 400)

        await self.request_code("expired@example.com")
        expired_email, expired_code = self.delivered[-1]
        self.clock.advance(601)
        expired = await self.verify_code(expired_email, expired_code)
        self.assertEqual(expired.status, 400)
        self.assertEqual(
            (await expired.json())["error"], "email_code_invalid_or_expired"
        )

    async def test_email_login_does_not_merge_telegram_account(self):
        telegram_user_id, _ = self.store.get_or_create_user_for_identity(
            "telegram", "123456"
        )
        await self.request_code("separate@example.com")
        email, code = self.delivered[-1]
        response = await self.verify_code(email, code)
        body = await response.json()

        self.assertEqual(response.status, 200)
        self.assertNotEqual(body["user"]["user_id"], telegram_user_id)
        self.assertTrue(body["account_created"])

    async def test_existing_email_identity_reuses_its_user(self):
        email_user_id, _ = self.store.get_or_create_user_for_identity(
            "email", "known@example.com"
        )
        await self.request_code("known@example.com")
        email, code = self.delivered[-1]
        response = await self.verify_code(email, code)
        body = await response.json()

        self.assertEqual(response.status, 200)
        self.assertEqual(body["user"]["user_id"], email_user_id)
        self.assertFalse(body["account_created"])

    async def test_resend_cooldown_is_reported(self):
        await self.request_code("resend@example.com")
        response = await self.request_code("resend@example.com")
        self.assertEqual(response.status, 429)
        self.assertEqual((await response.json())["retry_after"], 60)

    async def test_mail_failure_does_not_expose_smtp_details(self):
        def fail_delivery(_email, _code):
            raise RuntimeError("private SMTP credentials")

        self.client.server.app["email_sender"] = fail_delivery
        response = await self.request_code("mail-failure@example.com")
        self.assertEqual(response.status, 503)
        body = await response.text()
        self.assertNotIn("private SMTP", body)
        self.assertNotIn("credentials", body)


if __name__ == "__main__":
    unittest.main()
