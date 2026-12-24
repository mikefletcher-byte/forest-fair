import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import manual_blogok as manual
import ok_publisher as pub
from test_ok_publisher import settings, Response


class ManualBlogOKTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "vkpict").mkdir()
        self.photo = self.root / "vkpict" / "image (11).jpeg"
        self.photo.write_bytes(b"\xff\xd8\xffmock")
        self.cfg, self.env = settings(self.root, mode="dry-run")
        self.addCleanup(patch.stopall)
        patch.object(pub, "ROOT", self.root).start()

    def message(self, text="/blogok", user_id=42, chat="private"):
        return Mock(text=text, from_user=Mock(id=user_id), chat=Mock(type=chat),
                    answer=AsyncMock(), answer_photo=AsyncMock())

    async def test_admin_preview_with_photo_and_no_network(self):
        msg = self.message()
        with patch.object(pub.aiohttp, "ClientSession", side_effect=AssertionError("network forbidden")):
            await manual.handle_command(msg, 42, cover_supplier=lambda:self.photo, env=self.env)
        msg.answer_photo.assert_awaited_once()
        cmd = msg.answer.await_args_list[-1].args[0].split("/blogok publish ")[-1]
        self.assertRegex(cmd, r"^[a-f0-9]{64}$")
        self.assertTrue((self.cfg.preview / "manual" / (cmd+".html")).exists())
        self.assertFalse(self.cfg.db.exists())

    async def test_unauthorized_private_and_channel(self):
        for msg in (self.message(user_id=99), self.message(chat="group")):
            await manual.handle_command(msg, 42, cover_supplier=lambda:self.photo, env=self.env)
            msg.answer.assert_not_awaited()
            msg.answer_photo.assert_not_awaited()
        self.assertFalse(self.cfg.preview.exists())

    async def test_disabled_no_network_and_stored_hash(self):
        _, fp = manual.prepare_preview(self.cfg, manual.TRIAL_TEXT, self.photo)
        with patch.object(pub.aiohttp, "ClientSession", side_effect=AssertionError("network forbidden")):
            self.assertEqual(await manual.publish_reviewed(self.cfg, fp, env=self.env), ("disabled", None))
        self.assertFalse(self.cfg.db.exists())

    async def test_tampered_photo_and_non_neutral_article(self):
        _, fp = manual.prepare_preview(self.cfg, manual.TRIAL_TEXT, self.photo)
        self.env["OK_PUBLISHER_MANUAL_BLOG"] = "1"
        self.photo.write_bytes(b"\xff\xd8\xffchanged")
        with patch.object(pub.aiohttp, "ClientSession", side_effect=AssertionError("network forbidden")):
            with self.assertRaisesRegex(pub.OKError, "preview_changed"):
                await manual.publish_reviewed(self.cfg, fp, env=self.env)
            with self.assertRaises(pub.OKError):
                manual.prepare_preview(self.cfg, "Чай лечит болезни", self.photo)
        self.assertFalse(self.cfg.db.exists())

    async def test_real_ledger_mock_publish_duplicate_and_unknown(self):
        _, fp = manual.prepare_preview(self.cfg, manual.TRIAL_TEXT, self.photo)
        self.env["OK_PUBLISHER_MANUAL_BLOG"] = "1"
        session = Mock()
        session_cm = Mock()
        session_cm.__aenter__ = AsyncMock(return_value=session)
        session_cm.__aexit__ = AsyncMock(return_value=False)
        session.post = Mock(return_value=Response("987"))
        with patch.object(pub.aiohttp, "ClientSession", return_value=session_cm), patch.object(pub.Client, "photo", AsyncMock(return_value="photo-id")) as photo:
            self.assertEqual(await manual.publish_reviewed(pub.Settings(self.env), fp, env=self.env), ("published", "987"))
            self.assertEqual(await manual.publish_reviewed(pub.Settings(self.env), fp, env=self.env), ("duplicate_or_pending", "987"))
            self.assertEqual(session.post.call_count, 1)
            photo.assert_awaited_once()
            _, fp2=manual.prepare_preview(self.cfg,"Чайная посуда. Выберите любимую чашку.",self.photo)
            session.post.return_value=Response(error=asyncio.TimeoutError())
            with self.assertRaises(pub.OKError):
                await manual.publish_reviewed(pub.Settings(self.env), fp2, env=self.env)
            self.assertEqual(await manual.publish_reviewed(pub.Settings(self.env),fp2,env=self.env),("duplicate_or_pending",None))
            self.assertEqual(session.post.call_count,2)
        self.assertEqual(self.env["OK_PUBLISHER_MODE"],"dry-run")
        self.assertEqual(self.env.get("OK_PUBLISHER_AUTO_BLOG","0"),"0")

    async def test_scheduled_dry_run_uses_original_cover(self):
        with patch.object(pub.aiohttp,"ClientSession",side_effect=AssertionError("network forbidden")):
            self.assertEqual(await pub.publish_scheduled_ok_blog("Чайная посуда.",self.photo,env=self.env),"review_required")
        import json
        data=json.loads(next(self.cfg.preview.glob("post-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(Path(data["photo"]["path"]).resolve(),self.photo.resolve())

    async def test_scheduled_review_original_cover_even_when_non_neutral(self):
        with patch.object(pub.aiohttp,"ClientSession",side_effect=AssertionError("network forbidden")):
            self.assertEqual(await pub.publish_scheduled_ok_blog("Чай и травяной сбор",self.photo,env=self.env),"review_required")
        import json
        data=json.loads(next(self.cfg.preview.glob("post-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(Path(data["photo"]["path"]).resolve(),self.photo.resolve())

    async def test_invalid_cover_no_product_fallback(self):
        other=self.root/"gaba_tea.jpg"
        other.write_bytes(b"\\xff\\xd8\\xfftest")
        with patch.object(pub.aiohttp,"ClientSession",side_effect=AssertionError("network forbidden")):
            self.assertEqual(await pub.publish_scheduled_ok_blog("Чай.",other,env=self.env),"skipped")
            with self.assertRaisesRegex(pub.OKError,"missing_blog_cover"):
                manual.prepare_preview(self.cfg,"Чай.",other)

    async def test_automatic_cover_requires_exact_review(self):
        self.env["OK_PUBLISHER_MODE"]="live"
        self.env["OK_PUBLISHER_AUTO_BLOG"]="1"
        with patch("cart.load_catalog",return_value={"gaba_tea":{"available":True}}), patch.object(pub.aiohttp,"ClientSession",side_effect=AssertionError("network forbidden")):
            self.assertEqual(await pub.publish_scheduled_ok_blog("Чай.",self.photo,env=self.env),"review_required")
        self.assertFalse(self.cfg.db.exists())

    async def test_automatic_cover_scope_and_policy_fail_closed(self):
        import hashlib
        self.env["OK_PUBLISHER_MODE"]="live"
        self.env["OK_PUBLISHER_AUTO_BLOG"]="1"
        h=hashlib.sha256(self.photo.read_bytes()).hexdigest()
        key="OK_PUBLISHER_AUTO_BLOG_COVER_APPROVALS"
        with patch("cart.load_catalog",return_value={"gaba_tea":{"available":True}}), patch.object(pub.aiohttp,"ClientSession",side_effect=AssertionError("network forbidden")):
            for value in ("", "999:"+h, self.cfg.group+":"+h+",bad", self.cfg.group+":"+"0"*64):
                self.env[key]=value
                self.assertEqual(await pub.publish_scheduled_ok_blog("Чай.",self.photo,env=self.env),"review_required")
            self.env[key]=self.cfg.group+":"+h
            self.assertEqual(await pub.publish_scheduled_ok_blog("Чай.",env=self.env),"review_required")
            self.assertEqual(await pub.publish_scheduled_ok_blog("Чай и травяной сбор.",self.photo,env=self.env),"skipped")
            self.assertEqual(await pub.publish_scheduled_ok_blog("Чай лечит болезни.",self.photo,env=self.env),"skipped")
            self.assertEqual(await pub.publish_scheduled_ok_blog("Случай из жизни.",self.photo,env=self.env),"skipped")
            self.assertEqual(await pub.publish_scheduled_ok_blog("Чай улучшает память.",self.photo,env=self.env),"skipped")
            self.env["OK_PUBLISHER_MODE"]="dry-run"
            self.assertEqual(await pub.publish_scheduled_ok_blog("Чай.",self.photo,env=self.env),"review_required")
            self.env["OK_PUBLISHER_MODE"]="live"
            self.env["OK_PUBLISHER_AUTO_BLOG"]="0"
            self.assertEqual(await pub.publish_scheduled_ok_blog("Чай.",self.photo,env=self.env),"review_required")
            self.env["OK_PUBLISHER_AUTO_BLOG"]="1"
            self.photo.write_bytes(b"\xff\xd8\xffchanged")
            self.assertEqual(await pub.publish_scheduled_ok_blog("Чай.",self.photo,env=self.env),"review_required")
        self.assertFalse(self.cfg.db.exists())

    async def test_automatic_approved_photo_needs_available_tea(self):
        import hashlib
        self.env["OK_PUBLISHER_MODE"]="live"
        self.env["OK_PUBLISHER_AUTO_BLOG"]="1"
        self.env["OK_PUBLISHER_AUTO_BLOG_COVER_APPROVALS"]=self.cfg.group+":"+hashlib.sha256(self.photo.read_bytes()).hexdigest()
        with patch("cart.load_catalog",return_value={"gaba_tea":{"available":False}}), patch.object(pub.aiohttp,"ClientSession",side_effect=AssertionError("network forbidden")):
            self.assertEqual(await pub.publish_scheduled_ok_blog("Чай.",self.photo,env=self.env),"skipped")
        self.assertFalse(self.cfg.db.exists())

    async def test_no_shared_index_consumption(self):
        import bot
        index=self.root/"index.txt"
        index.write_text("44")
        with patch.object(bot,"BLOG_INDEX_FILE",str(index)):
            self.assertEqual(bot.get_blog_index(),44)
            self.assertEqual(index.read_text(),"44")
            self.assertEqual(bot.get_and_advance_blog_index(),44)
            self.assertEqual(index.read_text(),"45")
