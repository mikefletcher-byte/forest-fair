import asyncio
import hashlib
import json
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import aiohttp

import ok_publisher as pub
import ok_market as market


def settings(root, mode="live", **kwargs):
    env = {"OK_PUBLISHER_MODE": mode, "OK_PUBLISHER_GROUP_ID": "123",
           "OK_PUBLISHER_APPLICATION_KEY": "FAKE_PUBLIC", "OK_PUBLISHER_ACCESS_TOKEN": "FAKE_TOKEN",
           "OK_PUBLISHER_APPLICATION_SECRET": "FAKE_SECRET", "OK_PUBLISHER_DB": str(root / "state.sqlite3"),
           "OK_PUBLISHER_PREVIEW_DIR": str(root / "previews")}
    env.update(kwargs)
    return pub.Settings(env), env


class Response:
    def __init__(self, value=None, status=200, error=None):
        self.value, self.status, self.error, self.headers = value, status, error, {}
    async def __aenter__(self):
        if self.error:
            raise self.error
        return self
    async def __aexit__(self, *args):
        return False
    async def json(self, **kwargs):
        return self.value


class TransportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.cfg, _ = settings(self.root)

    def test_signature(self):
        data = pub.signed_fields("users.hasAppPermission", {"ext_perm": "GROUP_CONTENT"}, "PUBLIC", "TOKEN", "SECRET")
        md5 = lambda s: hashlib.md5(s.encode(), usedforsecurity=False).hexdigest()
        expected = md5("__online=falseapplication_key=PUBLICext_perm=GROUP_CONTENTformat=jsonmethod=users.hasAppPermission" + md5("TOKENSECRET"))
        self.assertEqual(data["sig"], expected)
        self.assertEqual(data["access_token"], "TOKEN")
        self.assertNotIn("SECRET", pub.compact(data))
        with self.assertRaises(pub.OKError):
            pub.signed_fields("market.add", {"sig": "override"}, "P", "T", "S")

    async def test_no_write_when_off(self):
        self.cfg.mode = "dry-run"
        session = Mock()
        client = pub.Client(session, self.cfg, allow_write=True)
        for method in ("market.add", "market.delete", "photosV2.getUploadUrl", "mediatopic.post"):
            with self.assertRaisesRegex(pub.OKError, "write_disabled"):
                await client.call(method)
        session.post.assert_not_called()

    async def test_reads_backoff_and_no_redirect(self):
        session = Mock()
        session.post.side_effect = [Response(status=429), Response(error=asyncio.TimeoutError()), Response(True)]
        sleep = AsyncMock()
        client = pub.Client(session, self.cfg, sleep=sleep)
        self.assertIs(await client.call("users.hasAppPermission", ext_perm="GROUP_CONTENT"), True)
        self.assertEqual(sleep.await_count, 2)
        self.assertTrue(all(c.args == (pub.API,) and c.kwargs["allow_redirects"] is False for c in session.post.call_args_list))

    async def test_write_never_retried_and_token_error_sanitized(self):
        session = Mock()
        session.post.return_value = Response(error=asyncio.TimeoutError("leak FAKE_TOKEN"))
        client = pub.Client(session, self.cfg, allow_write=True)
        with self.assertRaisesRegex(pub.OKError, "^network$"):
            await client.call("mediatopic.post")
        self.assertEqual(session.post.call_count, 1)
        session.post.return_value = Response({"error_code": 102, "error_msg": "hidden FAKE_SECRET"})
        with self.assertRaisesRegex(pub.OKError, "^auth:102$"):
            await client.call("market.getProducts")
        self.assertEqual(session.post.call_count, 2)

    async def test_upload_token_and_no_commit(self):
        path = self.root / "cover.jpg"
        path.write_bytes(b"\xff\xd8\xfffixture")
        session = Mock()
        session.post.side_effect = [Response({"upload_url": "https://upload.ok.ru/upload?signed=mock"}),
                                    Response({"photos": {"photo-id": {"token": "FAKE_PHOTO_TOKEN"}}})]
        client = pub.Client(session, self.cfg, allow_write=True)
        self.assertEqual(await client.photo(path, expected_hash=hashlib.sha256(b"\xff\xd8\xfffixture").hexdigest()), "FAKE_PHOTO_TOKEN")
        self.assertEqual(session.post.call_count, 2)
        self.assertEqual(session.post.call_args_list[0].kwargs["data"]["method"], "photosV2.getUploadUrl")
        self.assertIsInstance(session.post.call_args_list[1].kwargs["data"], aiohttp.FormData)
        self.assertNotIn("access_token", str(session.post.call_args_list[1].kwargs["data"]))

    async def test_upload_host_and_changed_image_rejected(self):
        path = self.root / "cover.jpg"
        path.write_bytes(b"\xff\xd8\xfffixture")
        session = Mock()
        session.post.return_value = Response({"upload_url": "https://ok.ru.evil.invalid/a"})
        client = pub.Client(session, self.cfg, allow_write=True)
        with self.assertRaisesRegex(pub.OKError, "invalid_upload_host"):
            await client.photo(path)
        self.assertEqual(session.post.call_count, 1)
        with self.assertRaisesRegex(pub.OKError, "photo_changed"):
            await client.photo(path, expected_hash="wrong")
        self.assertEqual(session.post.call_count, 1)


    async def test_verified_okcdn_upload_host(self):
        path = self.root / "cover.jpg"
        path.write_bytes(b"\xff\xd8\xfffixture")
        for host in ("iugp.okcdn.ru", "iugp.okcdn.ru:443", "IUGP.OKCDN.RU", "upload.ok.ru",
                     "upload.odnoklassniki.ru", "i.mycdn.me"):
            with self.subTest(host=host):
                url = "https://" + host + "/upload?fixture=mock"
                session = Mock()
                session.post.side_effect = [Response({"upload_url": url}),
                    Response({"photos": {"photo-id": {"token": "FAKE_PHOTO_TOKEN"}}})]
                client = pub.Client(session, self.cfg, allow_write=True)
                self.assertEqual(await client.photo(path), "FAKE_PHOTO_TOKEN")
                self.assertEqual(session.post.call_count, 2)
                self.assertEqual(session.post.call_args_list[1].args, (url,))
                self.assertFalse(session.post.call_args_list[1].kwargs["allow_redirects"])

    async def test_upload_url_malformed_or_unverified_blocked(self):
        path = self.root / "cover.jpg"
        path.write_bytes(b"\xff\xd8\xfffixture")
        urls = [
            "http://iugp.okcdn.ru/a", "ftp://iugp.okcdn.ru/a", "//iugp.okcdn.ru/a",
            "https://iugp.okcdn.ru:444/a", "https://iugp.okcdn.ru:/a",
            "https://iugp.okcdn.ru:bad/a", "https://iugp.okcdn.ru:99999/a",
            "https://okcdn.ru/a", "https://another.okcdn.ru/a",
            "https://iugp.okcdn.ru.evil.invalid/a", "https://eviliugp.okcdn.ru/a",
            "https://iugp.okcdn.ru@evil.invalid/a", "https://evil.invalid@iugp.okcdn.ru/a",
            "https://@iugp.okcdn.ru/a", "https://iugp.okcdn.ru./a",
            "https://iugp%2eokcdn.ru/a", "https://iugp.okcdn.ru\\@evil.invalid/a",
            "https://iugp.okcdn.ru/a#fragment", "https://iugp.okcdn.ru/\npath",
            "https://127.0.0.1/a", "https://[::1]/a", "https://[bad/a",
            "https://ok.ru.evil.invalid/a", "https://fakeok.ru/a",
        ]
        for url in urls:
            with self.subTest(url=url):
                session = Mock()
                session.post.return_value = Response({"upload_url": url})
                client = pub.Client(session, self.cfg, allow_write=True)
                with self.assertRaisesRegex(pub.OKError, "^invalid_upload_host$"):
                    await client.photo(path)
                self.assertEqual(session.post.call_count, 1)

    async def test_photo_redirect_is_never_followed(self):
        path = self.root / "cover.jpg"
        path.write_bytes(b"\xff\xd8\xfffixture")
        for status in (301, 302, 307, 308):
            with self.subTest(status=status):
                session = Mock()
                redirect = Response(status=status)
                redirect.headers["Location"] = "https://evil.invalid/a"
                session.post.side_effect = [Response({"upload_url": "https://iugp.okcdn.ru/a"}), redirect]
                client = pub.Client(session, self.cfg, allow_write=True)
                with self.assertRaisesRegex(pub.OKError, "^upload_http:" + str(status) + "$"):
                    await client.photo(path)
                self.assertEqual(session.post.call_count, 2)
                self.assertFalse(session.post.call_args_list[1].kwargs["allow_redirects"])


    async def test_png_disguised_as_jpg_uses_actual_mime(self):
        path = self.root / "cover.jpg"
        data = b"\x89PNG\r\n\x1a\nfixture"
        path.write_bytes(data)
        session = Mock()
        session.post.side_effect = [Response({"upload_url": "https://iugp.okcdn.ru/a"}),
                                    Response({"photos": {"photo-id": {"token": "FAKE_PHOTO_TOKEN"}}})]
        client = pub.Client(session,self.cfg,allow_write=True)
        self.assertEqual(await client.photo(path,expected_hash=hashlib.sha256(data).hexdigest()),"FAKE_PHOTO_TOKEN")
        form=session.post.call_args_list[1].kwargs["data"]
        fields=form._fields
        self.assertEqual(fields[0][0]["filename"],"photo.png")
        self.assertEqual(fields[0][1]["Content-Type"],"image/png")
        self.assertEqual(fields[0][2],data)
        path.write_bytes(b"not an image")
        session.reset_mock()
        with self.assertRaisesRegex(pub.OKError,"invalid_photo_format"):
            await client.photo(path)
        session.post.assert_not_called()


class BlogTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.cfg, self.env = settings(self.root)

    def test_format_and_mixed_store_footer(self):
        text = """<b>История чая</b>\nЧайная культура.\n\n🛒 <a href='https://forest-fair.ru/'>Онлайн-витрина «Forest Fair»</a>\n(не забудьте использовать промокод FOREST10 на скидку 10%!)."""
        preview = pub.blog_preview(text)
        self.assertEqual(preview["text"], "История чая\nЧайная культура.")
        self.assertEqual(preview["link"], pub.TEA_LINK)
        with self.assertRaises(pub.OKError):
            pub.blog_preview("Чай и мухомор")
        with self.assertRaises(pub.OKError):
            pub.blog_preview("Тема без чая? лечение")
        with self.assertRaises(pub.OKError):
            pub.blog_preview("Неподходящий текст")

    async def test_off_and_dry_run_no_network(self):
        with patch.object(pub.aiohttp, "ClientSession", side_effect=AssertionError("network forbidden")):
            self.env["OK_PUBLISHER_MODE"] = "off"
            self.assertEqual(await pub.publish_ok_blog("Чай", env=self.env), "off")
            self.assertFalse(self.cfg.preview.exists())
            self.env["OK_PUBLISHER_MODE"] = "dry-run"
            self.assertEqual(await pub.publish_ok_blog("Чай", env=self.env), "review_required")
        self.assertEqual(len(list(self.cfg.preview.glob("post-*.json"))), 1)
        self.assertFalse(self.cfg.db.exists())

    async def test_independent_cli_preview_and_unapproved_send(self):
        article = self.root / "article.txt"
        article.write_text("История чая. Чайная культура.", encoding="utf-8")
        args = Mock(preview_file=str(article), photo=None, send_approved=None)
        with patch.object(pub, "Settings", return_value=self.cfg), \
             patch.object(pub.aiohttp, "ClientSession", side_effect=AssertionError("network forbidden")), \
             patch("builtins.print"):
            await pub.cli(args)
            self.assertEqual(len(list(self.cfg.preview.glob("post-*.json"))), 1)
            args.preview_file = None
            args.send_approved = "a" * 64
            with self.assertRaisesRegex(pub.OKError, "approval_required"):
                await pub.cli(args)
        self.assertFalse(self.cfg.db.exists())

    async def test_duplicate_and_unknown_post(self):
        preview = pub.blog_preview("Чайная культура: чай.", group=self.cfg.group)
        self.cfg.approved = {pub.post_hash(preview)}
        client = Mock(settings=self.cfg, allow_write=True)
        client.call = AsyncMock(return_value="987")
        ledger = pub.Ledger(self.cfg.db)
        self.assertEqual(await pub.send_blog(client, ledger, preview), "published")
        self.assertEqual(await pub.send_blog(client, ledger, preview), "duplicate_or_pending")
        self.assertEqual(client.call.await_count, 1)
        other = pub.blog_preview("Чай и история.", group=self.cfg.group)
        self.cfg.approved.add(pub.post_hash(other))
        client.call.side_effect = pub.OKError("network")
        with self.assertRaises(pub.OKError):
            await pub.send_blog(client, ledger, other)
        self.assertEqual(await pub.send_blog(client, ledger, other), "duplicate_or_pending")
        self.assertEqual(client.call.await_count, 2)

    async def test_approval_and_photo_post_payload(self):
        path = self.root / "gaba_tea.jpg"
        path.write_bytes(b"photo-fixture")
        preview = pub.blog_preview("Чай и история.", path, group=self.cfg.group)
        client = Mock(settings=self.cfg, allow_write=True)
        client.call = AsyncMock(return_value="987")
        client.photo = AsyncMock(return_value="FAKE_PHOTO_TOKEN")
        ledger = pub.Ledger(self.cfg.db)
        self.assertEqual(await pub.send_blog(client, ledger, preview), "review_required")
        client.call.assert_not_called()
        self.cfg.approved = {pub.post_hash(preview)}
        self.assertEqual(await pub.send_blog(client, ledger, preview), "published")
        params = client.call.await_args.kwargs
        self.assertEqual(params["type"], "GROUP_THEME")
        media = json.loads(params["attachment"])["media"]
        self.assertEqual([x["type"] for x in media], ["text", "photo", "link"])


class FakeMarket:
    """In-memory server; no real API, all response shapes based on official method types."""
    def __init__(self, cfg):
        self.settings, self.allow_write = cfg, True
        self.catalogs = {k: str(i + 10) for i, k in enumerate(market.CATALOG_NAMES)}
        self.remote, self.calls = {}, []
        self.failure = None

    async def photo(self, path, *, expected_hash):
        assert hashlib.sha256(Path(path).read_bytes()).hexdigest() == expected_hash
        return "FAKE_PHOTO_TOKEN"

    async def call(self, method, **params):
        self.calls.append(method)
        if method == "market.getCatalogsByGroup":
            return {"has_more": False, "catalogs": [{"id": self.catalogs[k], "name": n, "group_id": self.settings.group}
                                                    for k, n in market.CATALOG_NAMES.items()]}
        if method in {"market.getProducts", "market.getByCatalog"}:
            values = [{"id": rid, "status": v["status"]} for rid, v in self.remote.items()
                      if method == "market.getProducts" or v["cid"] == params["catalog_id"]]
            return {"has_more": False, "short_products": values}
        if method == "market.getByIds":
            items = []
            for rid in params["product_ids"].split(","):
                if rid not in self.remote:
                    continue
                v = self.remote[rid]
                items.append({"id": rid, "owner_ref": "group:" + self.settings.group, "media": [
                    {"type": "text", "text": v["title"]}, {"type": "text", "text": v["desc"]},
                    {"type": "photo", "photo_infos": [{}]},
                    {"type": "product", "partner_link": v["url"], "product_price_number": str(v["price"]) + ".00",
                     "product_lifetime": 30, "product_status": v["status"]}]})
            return {"products": items}
        if self.failure == method:
            raise pub.OKError("network")
        if method in ("market.add", "market.edit"):
            media = json.loads(params["attachment"])["media"]
            assert [v["type"] for v in media] == ["text", "text", "photo", "product"]
            rid = params.get("product_id", str(100 + len(self.remote)))
            status = self.remote.get(rid, {}).get("status", "ACTIVE")
            self.remote[rid] = {"title": media[0]["text"], "desc": media[1]["text"], "price": media[-1]["price"],
                                "url": media[-1]["partner_link"], "cid": params["catalog_ids"], "status": status}
            return {"success": True, "product_id": rid}
        if method == "market.setStatus":
            self.remote[params["product_id"]]["status"] = params["product_status"]
            return {"success": True}
        raise AssertionError(method)


class MarketTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.cfg, self.env = settings(self.root)
        self.client = FakeMarket(self.cfg)
        self.ledger = pub.Ledger(self.cfg.db)
        self.order = {"gaba_tea": {"title": "Чай", "baseGrams": 50, "basePrice": 1000, "minGrams": 50, "available": True},
                      "unapproved_product": {"available": True}}
        self.write_order()
        (self.root / "Pictures").mkdir()
        (self.root / "Pictures" / "tea.jpg").write_bytes(b"fixture")
        page = self.root / "products" / "tea"
        page.mkdir(parents=True)
        data = {"@type": "Product", "sku": "gaba_tea", "name": "Чай ГАБА",
                "image": ["https://forest-fair.ru/Pictures/tea.jpg"],
                "offers": {"url": "https://forest-fair.ru/products/tea/"}}
        (page / "index.html").write_text('<script type="application/ld+json">' + json.dumps(data) +
                                       '</script><p class="lead">Чай ферментированный.</p>', encoding="utf-8")

    def write_order(self):
        (self.root / "order_catalog.json").write_text(json.dumps(self.order), encoding="utf-8")

    async def plan(self):
        known = self.ledger.products(self.cfg.group)
        desired, excluded = market.load_desired(self.root)
        cats, remote = await market.snapshot(self.client, known)
        return market.build_plan(self.cfg.group, desired, excluded, cats, remote, known, online=True,
                                 pending=market.pending_skus(self.ledger, self.cfg.group, desired))

    async def apply(self, plan):
        return await market.apply_plan(self.client, self.ledger, self.root, plan, pub.digest(plan))

    async def test_idempotent_create_edit_price_photo_close_reopen(self):
        plan = await self.plan()
        self.assertEqual(plan["rows"][0]["action"], "create")
        self.assertEqual(plan["excluded"][0]["action"], "skip_policy")
        self.assertFalse(self.cfg.db.exists())
        await self.apply(plan)
        self.assertEqual(len(self.client.remote), 1)
        plan = await self.plan()
        self.assertEqual(plan["rows"][0]["action"], "noop")
        await self.apply(plan)
        self.assertEqual(self.client.calls.count("market.add"), 1)
        self.order["gaba_tea"]["basePrice"] = 1200
        self.write_order()
        self.assertEqual((await self.plan())["rows"][0]["action"], "edit")
        await self.apply(await self.plan())
        self.assertEqual(self.client.remote["100"]["price"], 1200)
        (self.root / "Pictures" / "tea.jpg").write_bytes(b"updated fixture")
        self.assertEqual((await self.plan())["rows"][0]["action"], "edit")
        await self.apply(await self.plan())
        self.order["gaba_tea"]["available"] = False
        self.write_order()
        self.assertEqual((await self.plan())["rows"][0]["action"], "close")
        await self.apply(await self.plan())
        self.assertEqual(self.client.remote["100"]["status"], "CLOSED")
        self.assertEqual((await self.plan())["rows"][0]["action"], "noop")
        self.order["gaba_tea"]["available"] = True
        self.write_order()
        self.assertEqual((await self.plan())["rows"][0]["action"], "reopen")
        await self.apply(await self.plan())
        self.assertEqual(self.client.remote["100"]["status"], "ACTIVE")
        self.assertNotIn("market.delete", self.client.calls)

    async def test_expiry_and_stale_plan(self):
        await self.apply(await self.plan())
        with closing(self.ledger.connect()) as db, db:
            db.execute("UPDATE products SET expires=?", (int(time.time()) + 100,))
        plan = await self.plan()
        self.assertEqual(plan["rows"][0]["action"], "renew")
        self.order["gaba_tea"]["basePrice"] = 1300
        self.write_order()
        with self.assertRaisesRegex(pub.OKError, "plan_changed"):
            await self.apply(plan)
        self.assertEqual(self.client.calls.count("market.edit"), 0)

    async def test_network_failure_blocks_new_attempt(self):
        self.client.failure = "market.add"
        plan = await self.plan()
        with self.assertRaisesRegex(pub.OKError, "network"):
            await self.apply(plan)
        new_plan = await self.plan()
        self.assertEqual(new_plan["rows"][0]["reason"], "unresolved_prior_write")
        await self.apply(new_plan)
        self.assertEqual(self.client.calls.count("market.add"), 1)

    async def test_duplicate_or_unknown_remote_blocks(self):
        plan = await self.plan()
        p = plan["rows"][0]["product"]
        self.client.remote["555"] = {"title": p["title"], "desc": p["description"], "price": p["price"],
                                     "url": p["url"], "cid": "10", "status": "ACTIVE"}
        self.assertEqual((await self.plan())["rows"][0]["action"], "adopt_edit")
        self.client.remote["556"] = dict(self.client.remote["555"])
        self.assertEqual((await self.plan())["rows"][0]["reason"], "duplicate_remote_url")
        self.client.remote.clear()
        self.client.remote["557"] = {"title": "unknown", "desc": "unknown", "price": 100, "url": "",
                                     "cid": "10", "status": "ACTIVE"}
        self.assertEqual((await self.plan())["rows"][0]["reason"], "unmatched_remote_items")

    async def test_offline_hash_and_approval_rejected(self):
        plan = await self.plan()
        plan["online"] = False
        with self.assertRaisesRegex(pub.OKError, "approval_required"):
            await self.apply(plan)
        self.assertNotIn("market.add", self.client.calls)

    async def test_scope_is_bound_to_plan(self):
        desired, excluded = market.load_desired(self.root)
        cats, remote = await market.snapshot(self.client, {})
        plan = market.build_plan(self.cfg.group, desired, excluded, cats, remote, {},
                                 online=True, scope=["gaba_tea"])
        self.assertEqual(plan["scope"], ["gaba_tea"])
        self.assertEqual(len(plan["rows"]), 1)
        await self.apply(plan)
        self.assertEqual(self.client.calls.count("market.add"), 1)
        with self.assertRaisesRegex(pub.OKError, "invalid_scope"):
            market.build_plan(self.cfg.group, desired, excluded, cats, remote, {},
                              online=True, scope=["unapproved_product"])

    async def test_incomplete_listing_fails_closed(self):
        client = Mock()
        client.call = AsyncMock(return_value={"short_products": [], "has_more": True, "anchor": "same"})
        with self.assertRaisesRegex(pub.OKError, "invalid_paging"):
            await market.paged(client, "market.getProducts", "short_products")


class IntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_ok_exception_does_not_escape_bot_hook(self):
        import bot
        with patch.object(bot, "publish_ok_blog", AsyncMock(side_effect=RuntimeError("unsafe detail"))):
            await bot.deliver_ok_blog("test", None)

    async def test_manual_blog_calls_existing_channels_before_ok_even_on_failure(self):
        import bot
        from aiogram.enums import ChatType
        message = Mock()
        message.from_user.id = 42
        message.chat.type = ChatType.PRIVATE
        message.delete = AsyncMock()
        order = []
        async def tg(*_a, **_kw):
            order.append("tg")
            raise RuntimeError("mock error")
        async def vk(*_a, **_kw):
            order.append("vk")
        async def ok(*_a, **_kw):
            order.append("ok")
            raise RuntimeError("mock error")
        with patch.object(bot, "check_and_save_manager", AsyncMock()), \
             patch.object(bot, "generate_blog_article", AsyncMock(return_value="Чай")), \
             patch.object(bot, "get_and_advance_blog_index", return_value=0), \
             patch.object(bot, "get_tg_blog_image_by_index", return_value=None), \
             patch.object(bot, "get_saved_id", return_value=42), \
             patch.object(bot, "publish_blog_to_telegram", tg), \
             patch.object(bot, "publish_vk_wall_post", vk), \
             patch.object(bot, "publish_ok_blog", ok):
            await bot.cmd_publish_blog_now(message, Mock())
        self.assertEqual(order, ["tg", "vk", "ok"])

    def test_real_checkout_preview(self):
        desired, excluded = market.load_desired(pub.ROOT)
        self.assertEqual(set(desired), set(market.ALLOWED))
        self.assertTrue(all(v["lifetime"] == 30 and v["url"].startswith("https://forest-fair.ru/products/") for v in desired.values()))
        self.assertTrue(excluded)
        self.assertEqual(set(market.CATALOG_NAMES), {"tea", "mushrooms", "herbs"})


class AuditBlogTests(unittest.IsolatedAsyncioTestCase):
    setUp = BlogTests.setUp

    async def test_v2_post_approval_bound_to_group_and_legacy_rejected(self):
        article = "Чай."
        legacy = pub.blog_preview(article)
        old = pub.digest({"text": legacy["text"], "link": legacy["link"], "photo": None})
        first = pub.blog_preview(article, group="123")
        second = pub.blog_preview(article, group="456")
        self.assertNotEqual(pub.post_hash(first), pub.post_hash(second))
        self.assertNotEqual(old, pub.post_hash(first))
        with self.assertRaisesRegex(pub.OKError, "legacy_or_invalid_post_approval"):
            pub.post_hash(legacy)
        client = Mock(settings=self.cfg, allow_write=True)
        client.call = AsyncMock(return_value="987")
        ledger = pub.Ledger(self.cfg.db)
        self.cfg.approved = {old}
        self.assertEqual(await pub.send_blog(client, ledger, legacy), "review_required")
        self.assertEqual(await pub.send_blog(client, ledger, first), "review_required")
        client.call.assert_not_called()
        self.assertFalse(self.cfg.db.exists())
        self.cfg.approved = {pub.post_hash(first)}
        self.assertEqual(await pub.send_blog(client, ledger, first), "published")
        self.cfg.group = "456"
        self.assertEqual(await pub.send_blog(client, ledger, first), "review_required")
        self.assertEqual(await pub.send_blog(client, ledger, second), "review_required")
        self.assertEqual(client.call.await_count, 1)
        self.cfg.approved = {pub.post_hash(second)}
        self.assertEqual(await pub.send_blog(client, ledger, second), "published")
        self.assertEqual([x.kwargs["gid"] for x in client.call.await_args_list], ["123", "456"])

    async def test_cli_cross_group_approval_rejected_before_network(self):
        preview = pub.blog_preview("Чай.", group="123")
        fingerprint = pub.post_hash(preview)
        self.cfg.preview.mkdir()
        (self.cfg.preview / ("post-" + fingerprint + ".json")).write_text(pub.compact(preview), encoding="utf-8")
        self.cfg.group = "456"
        self.cfg.approved = {fingerprint}
        args = Mock(preview_file=None, send_approved=fingerprint)
        with patch.object(pub, "Settings", return_value=self.cfg), \
             patch.object(pub.aiohttp, "ClientSession", side_effect=AssertionError("network forbidden")):
            with self.assertRaisesRegex(pub.OKError, "preview_changed"):
                await pub.cli(args)
        self.assertFalse(self.cfg.db.exists())


class AuditMarketTests(unittest.IsolatedAsyncioTestCase):
    setUp = MarketTests.setUp
    write_order = MarketTests.write_order
    plan = MarketTests.plan
    apply = MarketTests.apply

    async def test_repeated_close_and_price_correction_at_fixed_time(self):
        with patch.object(pub.time, "time", return_value=1800000000):
            initial = await self.plan()
            await self.apply(initial)
            self.order["gaba_tea"]["available"] = False
            self.write_order()
            old_close = await self.plan()
            await self.apply(old_close)
            self.order["gaba_tea"]["available"] = True
            self.write_order()
            self.assertEqual(await self.apply(await self.plan()), [("gaba_tea", "reopen")])
            self.order["gaba_tea"]["available"] = False
            self.write_order()
            second_close = await self.plan()
            self.assertNotEqual(pub.digest(old_close), pub.digest(second_close))
            with self.assertRaisesRegex(pub.OKError, "plan_changed"):
                await self.apply(old_close)
            self.assertEqual(await self.apply(second_close), [("gaba_tea", "close")])
            self.assertEqual(self.client.remote["100"]["status"], "CLOSED")
            self.order["gaba_tea"]["available"] = True
            self.write_order()
            await self.apply(await self.plan())
            self.client.remote["100"]["price"] = 777
            edit1 = await self.plan()
            self.assertEqual(await self.apply(edit1), [("gaba_tea", "edit")])
            self.client.remote["100"]["price"] = 777
            edit2 = await self.plan()
            self.assertNotEqual(pub.digest(edit1), pub.digest(edit2))
            self.assertEqual(await self.apply(edit2), [("gaba_tea", "edit")])
            self.assertEqual(self.client.remote["100"]["price"], 1000)
            self.assertEqual(self.client.calls.count("market.add"), 1)
            self.assertEqual(self.client.calls.count("market.setStatus"), 4)
            self.assertEqual(self.client.calls.count("market.edit"), 2)
            self.assertEqual(self.ledger.products("123")["gaba_tea"]["revision"], 7)
            self.assertEqual((await self.plan())["rows"][0]["action"], "noop")

    async def test_uncertain_edit_blocks_even_if_remote_change_visible(self):
        await self.apply(await self.plan())
        self.client.remote["100"]["price"] = 777
        self.client.failure = "market.edit"
        with self.assertRaisesRegex(pub.OKError, "network"):
            await self.apply(await self.plan())
        self.client.failure = None
        self.client.remote["100"]["price"] = 1000
        self.order["gaba_tea"]["basePrice"] = 2000
        self.write_order()
        plan = await self.plan()
        self.assertEqual(plan["rows"][0]["reason"], "unresolved_prior_write")
        await self.apply(plan)
        self.assertEqual(self.client.calls.count("market.edit"), 1)

    async def test_duplicate_local_urls_block_even_scoped(self):
        desired, excluded = market.load_desired(self.root)
        desired["gaba_topaz"] = dict(desired["gaba_tea"])
        for url in (desired["gaba_tea"]["url"], desired["gaba_tea"]["url"] + "index.html"):
            desired["gaba_topaz"]["url"] = url
            plan = market.build_plan("123", desired, excluded, self.client.catalogs, {}, {})
            self.assertEqual([row["reason"] for row in plan["rows"]], ["duplicate_local_url"] * 2)
            scoped = market.build_plan("123", desired, excluded, self.client.catalogs, {}, {}, scope=["gaba_tea"])
            self.assertEqual(scoped["rows"][0]["reason"], "duplicate_local_url")

    async def test_remote_id_owned_by_removed_or_other_sku_not_adopted(self):
        desired, excluded = market.load_desired(self.root)
        p = desired["gaba_tea"]
        remote = {"100": {"url": p["url"], "status": "ACTIVE", "catalogs": ["10"]}}
        known = {"gaba_topaz": {"remote_id": "100", "status": "ACTIVE", "fingerprint": "old"}}
        plan = market.build_plan("123", desired, excluded, self.client.catalogs, remote, known)
        row = next(r for r in plan["rows"] if r["sku"] == "gaba_tea")
        self.assertEqual(row["reason"], "remote_id_assigned_to_other_sku")
        known["gaba_tea"] = dict(known["gaba_topaz"])
        plan = market.build_plan("123", desired, excluded, self.client.catalogs, remote, known)
        self.assertEqual(plan["rows"][0]["reason"], "remote_id_assigned_to_other_sku")

    async def test_manual_sold_closed_auto_closed_preserved(self):
        await self.apply(await self.plan())
        for status in ("SOLD", "CLOSED", "AUTO_CLOSED", "OUT_OF_STOCK"):
            self.client.remote["100"]["status"] = status
            for available in (True, False):
                self.order["gaba_tea"]["available"] = available
                self.write_order()
                plan = await self.plan()
                self.assertEqual(plan["rows"][0]["action"], "blocked")
                await self.apply(plan)
                self.assertEqual(self.client.remote["100"]["status"], status)
        self.assertNotIn("market.setStatus", self.client.calls)
        self.assertNotIn("market.edit", self.client.calls)

    async def test_legacy_closed_and_pending_migration_fails_closed(self):
        import sqlite3
        with closing(sqlite3.connect(self.cfg.db)) as db, db:
            db.execute("CREATE TABLE operations (key TEXT PRIMARY KEY,state TEXT NOT NULL,remote_id TEXT,created INTEGER NOT NULL)")
            db.execute("CREATE TABLE products (group_id TEXT,sku TEXT,remote_id TEXT,fingerprint TEXT,status TEXT,expires INTEGER,PRIMARY KEY(group_id,sku),UNIQUE(group_id,remote_id))")
            db.execute("INSERT INTO products VALUES ('123','gaba_tea','100','legacy','CLOSED',1800000000)")
            db.execute("INSERT INTO operations VALUES ('market:123:gaba_tea:old','pending',NULL,0)")
        old = self.ledger.products("123")["gaba_tea"]
        self.assertFalse(old["closed_by_sync"])
        self.assertEqual(old["revision"], 0)
        self.assertEqual(market.pending_skus(self.ledger,"123",{}), {"gaba_tea"})
        with closing(self.ledger.connect()):
            pass
        self.assertFalse(self.ledger.products("123")["gaba_tea"]["closed_by_sync"])
        self.assertIsNone(self.ledger.reserve_product("123","gaba_tea",0,"new"))
        desired, excluded = market.load_desired(self.root)
        remote = {"100": {"url":desired["gaba_tea"]["url"],"status":"CLOSED","catalogs":["10"]}}
        plan = market.build_plan("123",desired,excluded,self.client.catalogs,remote,self.ledger.products("123"))
        self.assertEqual(plan["rows"][0]["reason"], "manual_closure_requires_review")

    async def test_server_timing_is_observation_not_confirmed_deadline(self):
        await self.apply(await self.plan())
        base = 1800000000000
        timing = market.timing_fields({"publication_date_ms": base,"created_ms": base-1000,"status_ttl": 90}, {"product_lifetime":30})
        self.assertEqual(timing["server_based_estimated_expires_at"], base//1000+30*86400)
        self.assertIsNone(timing["server_confirmed_expires_at"])
        self.assertEqual(timing["status_ttl_raw"],90)
        self.assertIsNone(market.timing_fields({"status_ttl": 900}, {"product_lifetime":30})["server_based_estimated_expires_at"])
        desired, excluded = market.load_desired(self.root)
        known = self.ledger.products("123")
        cats, remote = await market.snapshot(self.client, known)
        remote["100"]["timing"] = timing
        first = market.build_plan("123",desired,excluded,cats,remote,known)
        remote["100"]["timing"]["status_ttl_raw"] = 89
        second = market.build_plan("123",desired,excluded,cats,remote,known)
        self.assertEqual(pub.digest(first),pub.digest(second))
        self.assertIsNone(first["rows"][0]["server_confirmed_expires_at"])
        self.assertGreater(first["rows"][0]["estimated_expires_at"],0)
        self.assertNotIn("status_ttl_raw",first["rows"][0]["remote"]["timing"])


    async def test_admin_status_changes_during_upload_blocks_edit(self):
        await self.apply(await self.plan())
        self.order["gaba_tea"]["basePrice"] = 1200
        self.write_order()
        plan = await self.plan()
        original_photo = self.client.photo

        async def change_status(path, **kwargs):
            result = await original_photo(path, **kwargs)
            self.client.remote["100"]["status"] = "SOLD"
            return result

        self.client.photo = change_status
        with self.assertRaisesRegex(pub.OKError, "remote_state_changed"):
            await self.apply(plan)
        self.assertEqual(self.client.remote["100"]["status"], "SOLD")
        self.assertNotIn("market.edit", self.client.calls)
        self.assertFalse(market.pending_skus(self.ledger, "123", {}))
        self.assertEqual((await self.plan())["rows"][0]["reason"], "manual_or_platform_status_requires_review")

    async def test_duplicate_details_response_stops_inventory(self):
        await self.apply(await self.plan())
        original = self.client.call

        async def duplicate(method, **params):
            result = await original(method, **params)
            if method == "market.getByIds":
                result["products"] += result["products"]
            return result

        self.client.call = duplicate
        with self.assertRaisesRegex(pub.OKError, "duplicate_remote_id"):
            await self.plan()

    def test_duplicate_source_json_keys_rejected(self):
        (self.root / "order_catalog.json").write_text('{"gaba_tea":{},"gaba_tea":{}}', encoding="utf-8")
        with self.assertRaisesRegex(pub.OKError,"duplicate_source_json_key"):
            market.load_desired(self.root)

    async def test_reopen_does_not_claim_extended_lifetime(self):
        with patch.object(pub.time,"time",return_value=1800000000):
            await self.apply(await self.plan())
            estimate = self.ledger.products("123")["gaba_tea"]["estimated_expires_at"]
            self.order["gaba_tea"]["available"] = False
            self.write_order()
            await self.apply(await self.plan())
        with patch.object(pub.time,"time",return_value=1800003600):
            self.order["gaba_tea"]["available"] = True
            self.write_order()
            await self.apply(await self.plan())
            self.assertEqual(self.ledger.products("123")["gaba_tea"]["estimated_expires_at"], estimate)
            self.assertIsNone((await self.plan())["rows"][0]["server_confirmed_expires_at"])


    async def test_admin_creates_same_url_during_photo_upload(self):
        plan = await self.plan()
        p = plan["rows"][0]["product"]
        original_photo = self.client.photo

        async def create_conflict(path, **kwargs):
            result = await original_photo(path, **kwargs)
            self.client.remote["777"] = {"title": p["title"], "desc": p["description"],
                                         "price": p["price"], "url": p["url"] + "index.html",
                                         "cid": "10", "status": "ACTIVE"}
            return result

        self.client.photo = create_conflict
        with self.assertRaisesRegex(pub.OKError, "plan_changed"):
            await self.apply(plan)
        self.assertEqual(len(self.client.remote), 1)
        self.assertNotIn("market.add", self.client.calls)
        self.assertFalse(market.pending_skus(self.ledger, "123", {}))
        with closing(self.ledger.read_only()) as db:
            self.assertEqual(db.execute("SELECT state FROM operations").fetchall(), [("cancelled",)])
        # Exact same plan can be freshly validated and retried after conflict disappears.
        self.client.remote.clear()
        self.client.photo = original_photo
        self.assertEqual(pub.digest(plan), pub.digest(await self.plan()))
        self.assertEqual(await self.apply(await self.plan()), [("gaba_tea", "create")])
        self.assertEqual(self.client.calls.count("market.add"), 1)

    async def test_admin_price_title_description_changes_during_upload(self):
        await self.apply(await self.plan())
        self.order["gaba_tea"]["basePrice"] = 1200
        self.write_order()
        original_photo = self.client.photo
        for field, altered in (("price", 1777), ("title", "Чай изменён"), ("desc", "Ручное описание")):
            plan = await self.plan()
            before = self.client.remote["100"][field]

            async def change(path, **kwargs):
                result = await original_photo(path, **kwargs)
                self.client.remote["100"][field] = altered
                return result

            self.client.photo = change
            with self.assertRaisesRegex(pub.OKError, "remote_state_changed"):
                await self.apply(plan)
            self.assertEqual(self.client.remote["100"][field], altered)
            self.assertNotIn("market.edit", self.client.calls)
            self.assertFalse(market.pending_skus(self.ledger, "123", {}))
            self.client.remote["100"][field] = before
        self.client.photo = original_photo
        self.assertEqual(await self.apply(await self.plan()), [("gaba_tea", "edit")])
        self.assertEqual(self.client.remote["100"]["price"], 1200)

    async def test_partial_edit_then_reopen_keeps_pending_if_admin_changes(self):
        await self.apply(await self.plan())
        self.order["gaba_tea"]["available"] = False
        self.write_order()
        await self.apply(await self.plan())
        self.order["gaba_tea"].update(available=True, basePrice=1500)
        self.write_order()
        plan = await self.plan()
        self.assertEqual(plan["rows"][0]["action"], "edit_then_reopen")
        original = self.client.call

        async def change(method, **params):
            result = await original(method, **params)
            if method == "market.edit":
                self.client.remote["100"]["price"] = 1999
            return result

        self.client.call = change
        with self.assertRaisesRegex(pub.OKError, "remote_state_changed"):
            await self.apply(plan)
        self.assertEqual(self.client.remote["100"]["price"], 1999)
        self.assertEqual(self.client.remote["100"]["status"], "CLOSED")
        self.assertEqual(market.pending_skus(self.ledger, "123", {}), {"gaba_tea"})
        self.assertEqual(self.client.calls.count("market.setStatus"), 1)

    async def test_cancel_before_card_write_does_not_cancel_post_dispatch_timeout(self):
        plan = await self.plan()
        original = self.client.photo

        async def upload_failure(path, **kwargs):
            raise pub.OKError("upload_failed")

        self.client.photo = upload_failure
        with self.assertRaisesRegex(pub.OKError, "upload_failed"):
            await self.apply(plan)
        self.assertEqual(market.pending_skus(self.ledger, "123", {}), set())
        self.client.photo = original
        self.client.failure = "market.add"
        with self.assertRaisesRegex(pub.OKError, "network"):
            await self.apply(await self.plan())
        self.assertEqual(market.pending_skus(self.ledger, "123", {}), {"gaba_tea"})
        self.assertEqual((await self.plan())["rows"][0]["reason"], "unresolved_prior_write")


    async def test_observed_compact_empty_inventory_only_with_corroboration(self):
        original = self.client.call

        async def compact_empty(method, **params):
            result = await original(method, **params)
            if method == "market.getCatalogsByGroup":
                for r in result["catalogs"]:
                    r["size"] = 0
            elif method in ("market.getProducts", "market.getByCatalog"):
                self.assertEqual(params.get("features"), "SHORT_PRODUCT.1")
                return {"inconsistent": False}
            return result

        self.client.call = compact_empty
        cats, remote = await market.snapshot(self.client, {})
        self.assertEqual(cats, self.client.catalogs)
        self.assertEqual(remote, {})
        desired, excluded = market.load_desired(self.root)
        plan = market.build_plan("123", desired, excluded, cats, remote, {}, online=True)
        self.assertEqual(plan["rows"][0]["action"], "create")

        async def conflict(method, **params):
            result = await compact_empty(method, **params)
            if method == "market.getCatalogsByGroup":
                result["catalogs"][0]["size"] = 1
            return result

        self.client.call = conflict
        with self.assertRaisesRegex(pub.OKError, "incomplete_inventory"):
            await market.snapshot(self.client, {})

    async def test_compact_empty_never_accepts_unknown_or_continuation(self):
        client = Mock()
        for value in ({}, {"inconsistent": True}, {"inconsistent": False, "anchor": "x"},
                      {"inconsistent": False, "totalCount": 1}, {"inconsistent": False, "has_more": True}):
            client.call = AsyncMock(return_value=value)
            with self.assertRaisesRegex(pub.OKError, "incomplete_inventory"):
                await market.paged(client, "market.getProducts", "short_products",
                                   features="SHORT_PRODUCT.1", allow_compact_empty=True)
        client.call = AsyncMock(side_effect=[{"has_more":True,"anchor":"x","short_products":[{"id":"1"}]},
                                             {"inconsistent":False}])
        with self.assertRaisesRegex(pub.OKError, "incomplete_inventory"):
            await market.paged(client, "market.getProducts", "short_products",
                               features="SHORT_PRODUCT.1", allow_compact_empty=True)
        client.call = AsyncMock(return_value={"inconsistent":False})
        with self.assertRaisesRegex(pub.OKError, "incomplete_inventory"):
            await market.paged(client, "market.getProducts", "short_products", features="SHORT_PRODUCT.1")
        with self.assertRaisesRegex(pub.OKError, "incomplete_inventory"):
            await market.paged(client, "market.getProducts", "short_products", allow_compact_empty=True)


    async def test_observed_nonempty_product_projection_and_noop(self):
        await self.apply(await self.plan())
        original = self.client.call

        async def observed(method, **params):
            result = await original(method, **params)
            if method == "market.getProducts":
                self.assertEqual(params["fields"], "*")
            elif method == "market.getByIds":
                self.assertEqual(params["fields"], "*")
                for product in result["products"]:
                    title, desc, photo, block = product["media"]
                    block.update(product_title=title["text"], product_ccy="RUB")
                    product["media"] = [block, desc,
                        {"type":"photo","photo_refs":["group_photo:5413476871443"]},
                        {"type":"catalog","catalog_refs":["catalog:" + self.client.catalogs["tea"]]}]
                    product["created_ms"] = 1797972016888
                    product["on_moderation"] = False
            return result
        self.client.call = observed
        plan = await self.plan()
        row = plan["rows"][0]
        self.assertEqual(row["action"], "noop")
        self.assertEqual(row["remote"]["photo_ids"], ["5413476871443"])
        self.assertEqual(row["remote"]["catalog_refs"], [self.client.catalogs["tea"]])
        self.assertIsNone(row["server_confirmed_expires_at"])
        await market.verify_before_existing_write(self.client,"123","100",row["remote"])
        self.assertEqual(self.client.calls.count("market.add"), 1)

    def test_observed_photo_reference_validation(self):
        block = {"type":"product","product_title":"Tea","partner_link":"https://forest-fair.ru/products/tea/"}
        topic = {"owner_ref":"group:123"}
        for photo in (
            {"type":"photo","photo_refs":["user_photo:1"]},
            {"type":"photo","photo_refs":["group_photo:bad"]},
            {"type":"photo","photo_refs":["group_photo:1","group_photo:1"]},
            {"type":"photo","photo_refs":[]},
            {"type":"photo","photo_refs":["group_photo:1"],"photo_infos":[{"id":"2"}]},
        ):
            with self.subTest(photo=photo):
                with self.assertRaises(pub.OKError):
                    market.product_projection(topic,block,[block,photo])
        for catalog in ({"type":"catalog","catalog_refs":["group:1"]},
                        {"type":"catalog","catalog_refs":["catalog:1","catalog:1"]}):
            with self.assertRaises(pub.OKError):
                market.product_projection(topic,block,[block,catalog])

    async def test_observed_catalog_conflict_blocks_snapshot(self):
        await self.apply(await self.plan())
        original = self.client.call

        async def conflicting(method, **params):
            result = await original(method, **params)
            if method == "market.getByIds":
                result["products"][0]["media"].append({"type":"catalog","catalog_refs":["catalog:999"]})
            return result
        self.client.call = conflicting
        with self.assertRaisesRegex(pub.OKError,"inconsistent_catalog_inventory"):
            await self.plan()
        self.assertEqual(self.client.calls.count("market.add"),1)

if __name__ == "__main__":
    unittest.main()


class ScheduledArticleTests(unittest.IsolatedAsyncioTestCase):
    async def test_current_only_dry_run_no_network(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            cfg, env=settings(root)
            env["OK_PUBLISHER_MODE"]="dry-run"
            env["OK_PUBLISHER_AUTO_BLOG"]="1"
            with patch.object(pub.aiohttp,"ClientSession",side_effect=AssertionError("network forbidden")):
                self.assertEqual(await pub.publish_scheduled_ok_blog("Чайная культура.",env=env),"review_required")
                self.assertEqual(await pub.publish_scheduled_ok_blog("Чай лечит болезни.",env=env),"skipped")
            self.assertEqual(len(list(cfg.preview.glob("post-*.json"))),1)
            self.assertEqual(len(list(cfg.preview.glob("post-*.html"))),1)
            self.assertFalse(cfg.db.exists())

    async def test_no_stale_approved_article(self):
        with tempfile.TemporaryDirectory() as d:
            cfg,env=settings(Path(d))
            env["OK_PUBLISHER_MODE"]="live"
            old=pub.blog_preview("Чайная церемония.",group=cfg.group)
            fp=pub.post_hash(old)
            cfg.preview.mkdir(parents=True)
            (cfg.preview/("post-"+fp+".json")).write_text(pub.compact(old),encoding="utf-8")
            env["OK_PUBLISHER_APPROVED_POSTS"]=fp
            with patch.object(pub.aiohttp,"ClientSession",side_effect=AssertionError("network forbidden")):
                self.assertEqual(await pub.publish_scheduled_ok_blog("Чайная посуда.",env=env),"review_required")

    async def test_automatic_cycle_reuses_generation_and_reserves_unknowns(self):
        import bot
        from datetime import datetime, timezone, timedelta
        with tempfile.TemporaryDirectory() as d:
            ledger=pub.Ledger(Path(d)/"schedule.sqlite3")
            gen=AsyncMock(return_value="Чайная культура.")
            tg=AsyncMock(side_effect=RuntimeError("network"))
            vk=AsyncMock(return_value=True)
            ok=AsyncMock(return_value="review_required")
            with patch.object(bot,"generate_blog_article",gen), \
                 patch.object(bot,"get_and_advance_blog_index",return_value=1), \
                 patch.object(bot,"get_tg_blog_image_by_index",return_value=None), \
                 patch.object(bot,"publish_blog_to_telegram",tg), \
                 patch.object(bot,"publish_vk_wall_post",vk), \
                 patch.object(bot,"deliver_ok_blog",ok):
                r=await bot.scheduled_blog_cycle(Mock(),"slot",ledger)
                self.assertEqual(r,{"tg":"failed","vk":True,"ok":"review_required"})
                self.assertEqual(await bot.scheduled_blog_cycle(Mock(),"slot",ledger),"duplicate_or_pending")
                gen.assert_awaited_once()
                self.assertEqual(ledger.pending("scheduled-blog:slot:tg"),("pending",))
                self.assertEqual(ledger.pending("scheduled-blog:slot:vk"),("done",))
                self.assertEqual(ok.await_count,1)
                self.assertEqual((await bot.scheduled_blog_cycle(Mock(),"next",ledger))["vk"],"duplicate_or_pending")
                vk.assert_awaited_once()
            now=datetime(2026,12,23,10,tzinfo=timezone(timedelta(hours=7)))
            first=bot.blog_next_run(now,ledger.path)
            self.assertEqual(first.hour,12)
            self.assertEqual(bot.blog_next_run(now.replace(hour=11),ledger.path),first)
            self.assertEqual(bot.blog_next_run(now.replace(hour=13),ledger.path).day,26)

    async def test_auto_live_current_only_and_pending_no_repeat(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            cfg,env=settings(root)
            env["OK_PUBLISHER_AUTO_BLOG"]="1"
            folder=root/"vkpict"; folder.mkdir()
            photo=folder/"image.jpeg"; photo.write_bytes(b"\xff\xd8\xffmock")
            import hashlib
            env["OK_PUBLISHER_AUTO_BLOG_COVER_APPROVALS"]=cfg.group+":"+hashlib.sha256(photo.read_bytes()).hexdigest()
            # Fake transport, real validation/reservation. No credentials leave process.
            session=Mock()
            session.post=Mock(return_value=Response("987"))
            session_cm=Mock()
            session_cm.__aenter__=AsyncMock(return_value=session)
            session_cm.__aexit__=AsyncMock(return_value=False)
            with patch.object(pub,"ROOT",root), patch.object(pub.aiohttp,"ClientSession",return_value=session_cm), patch.object(pub.Client,"photo",AsyncMock(return_value="photo-id")) as upload:
                self.assertEqual(await pub.publish_scheduled_ok_blog("Чайная посуда.",photo,env=env),"published")
                self.assertEqual(await pub.publish_scheduled_ok_blog("Чайная посуда.",photo,env=env),"duplicate_or_pending")
                self.assertEqual(session.post.call_count,1)
                session.post.return_value=Response(error=asyncio.TimeoutError())
                self.assertEqual(await pub.publish_scheduled_ok_blog("Чайная церемония.",photo,env=env),"skipped")
                self.assertEqual(await pub.publish_scheduled_ok_blog("Чайная церемония.",photo,env=env),"duplicate_or_pending")
                self.assertEqual(session.post.call_count,2)
                self.assertEqual(upload.await_count,2)

    async def test_resume_only_unattempted_platforms_after_interruption(self):
        import bot
        from datetime import datetime, timezone, timedelta
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/"schedule.sqlite3"
            ledger=pub.Ledger(path)
            slot="2026-12-24T12:00:00+07:00"
            gen=AsyncMock(return_value="Чайная культура.")
            tg=AsyncMock(side_effect=asyncio.CancelledError)
            vk=AsyncMock(return_value=True)
            ok=AsyncMock(return_value="published")
            with patch.object(bot,"generate_blog_article",gen), \
                 patch.object(bot,"get_and_advance_blog_index",return_value=3), \
                 patch.object(bot,"get_tg_blog_image_by_index",return_value=None), \
                 patch.object(bot,"publish_blog_to_telegram",tg), \
                 patch.object(bot,"publish_vk_wall_post",vk), \
                 patch.object(bot,"deliver_ok_blog",ok):
                with self.assertRaises(asyncio.CancelledError):
                    await bot.scheduled_blog_cycle(Mock(),slot,ledger)
                self.assertEqual(ledger.pending("scheduled-blog:"+slot+":tg"),("pending",))
                self.assertIsNone(ledger.pending("scheduled-blog:"+slot+":vk"))
                fresh=pub.Ledger(path)
                now=datetime.fromisoformat("2026-12-24T12:30:00+07:00")
                self.assertEqual(bot._latest_blog_resume(fresh,now),slot)
                result=await bot.scheduled_blog_cycle(Mock(),slot,fresh)
                self.assertEqual(result,{"tg":"duplicate_or_pending","vk":True,"ok":"published"})
                gen.assert_awaited_once()
                tg.assert_awaited_once()
                vk.assert_awaited_once()
                ok.assert_awaited_once()
                self.assertEqual(vk.call_args.args[1],"Чайная культура.")
                self.assertIsNone(bot._latest_blog_resume(fresh,now))

    async def test_generation_interrupted_never_regenerates(self):
        import bot
        with tempfile.TemporaryDirectory() as d:
            ledger=pub.Ledger(Path(d)/"schedule.sqlite3")
            gen=AsyncMock(side_effect=asyncio.CancelledError)
            with patch.object(bot,"generate_blog_article",gen):
                with self.assertRaises(asyncio.CancelledError):
                    await bot.scheduled_blog_cycle(Mock(),"slot",ledger)
                self.assertEqual(await bot.scheduled_blog_cycle(Mock(),"slot",ledger),"duplicate_or_pending")
                gen.assert_awaited_once()

    async def test_telegram_uncertain_caption_does_not_send_text_again(self):
        import bot
        with tempfile.TemporaryDirectory() as d:
            photo=Path(d)/"cover.jpg"
            photo.write_bytes(b"fixture")
            tg=Mock(send_photo=AsyncMock(side_effect=TimeoutError),send_message=AsyncMock())
            self.assertFalse(await bot.publish_blog_to_telegram(tg,"@group","Чай",str(photo),stop_on_uncertain=True))
            tg.send_photo.assert_awaited_once()
            tg.send_message.assert_not_awaited()

    def test_seed_migration_persists_across_processes(self):
        import bot
        from datetime import datetime
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/"schedule.sqlite3"
            now=datetime.fromisoformat("2026-12-23T19:00:00+07:00")
            actual="2026-12-24T12:00:00+07:00"
            self.assertEqual(bot.blog_next_run(now,path,initial_seed=actual).isoformat(),actual)
            self.assertEqual(bot.blog_next_run(now,path,initial_seed="2026-12-26T12:00:00+07:00").isoformat(),actual)
            after=datetime.fromisoformat("2026-12-24T12:06:00+07:00")
            self.assertEqual(bot.blog_next_run(after,path).isoformat(),"2026-12-27T12:00:00+07:00")
            later=datetime.fromisoformat("2026-12-26T11:00:00+07:00")
            self.assertEqual(bot.blog_next_run(later,path).isoformat(),"2026-12-27T12:00:00+07:00")
            with self.assertRaises(ValueError):
                bot.blog_next_run(now,Path(d)/"bad.sqlite3",initial_seed="2026-12-24T11:00:00+07:00")

    async def test_resume_keeps_success_and_unknown_and_blocks_new_ok_policy(self):
        import bot, os
        with tempfile.TemporaryDirectory() as d:
            ledger=pub.Ledger(Path(d)/"schedule.sqlite3")
            slot="2026-12-24T12:00:00+07:00"
            gen=AsyncMock(return_value="Чай.")
            tg=AsyncMock(return_value=True)
            vk=AsyncMock(side_effect=asyncio.CancelledError)
            ok=AsyncMock(return_value="published")
            with patch.object(bot,"generate_blog_article",gen), \
                 patch.object(bot,"get_and_advance_blog_index",return_value=3), \
                 patch.object(bot,"get_tg_blog_image_by_index",return_value=None), \
                 patch.object(bot,"publish_blog_to_telegram",tg), \
                 patch.object(bot,"publish_vk_wall_post",vk), \
                 patch.object(bot,"deliver_ok_blog",ok):
                with patch.dict(os.environ,{"OK_PUBLISHER_MODE":"off"}):
                    with self.assertRaises(asyncio.CancelledError):
                        await bot.scheduled_blog_cycle(Mock(),slot,ledger)
                self.assertEqual(ledger.pending("scheduled-blog:"+slot+":tg"),("done",))
                self.assertEqual(ledger.pending("scheduled-blog:"+slot+":vk"),("pending",))
                with patch.dict(os.environ,{"OK_PUBLISHER_MODE":"live","OK_PUBLISHER_AUTO_BLOG":"1"}):
                    result=await bot.scheduled_blog_cycle(Mock(),slot,ledger)
                self.assertEqual(result["ok"],"policy_changed")
                tg.assert_awaited_once()
                vk.assert_awaited_once()
                ok.assert_not_awaited()
