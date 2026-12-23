import asyncio
import hashlib
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import welcome_posts as w
import welcome_adapters as a
import ok_publisher as ok

class MockAdapter:
    def __init__(self,fail=None):
        self.fail=fail;self.writes=0;self.pins=0;self.reads=0
    async def preflight(self,s):
        self.reads+=1
        if self.fail=="preflight":raise w.WelcomeError("preflight_failed")
        if self.fail=="changed" and self.reads==3:return {"changed":True}
        return None
    async def prepare(self,s,b):
        if self.fail=="prepare":raise w.WelcomeError("prepare_failed")
        return "mock"
    async def write(self,s,b,p):
        self.writes+=1
        if self.fail=="write":raise TimeoutError()
        await asyncio.sleep(0)
        return s.old_id if s.action=="edit" else "123"
    async def verify(self,s,r,b,p):
        if self.fail=="readback":raise w.WelcomeError("readback_failed")
        if self.fail=="manual":return "manual"
        return "pinned" if self.pins else "unpinned"
    async def pin(self,s,r,b):
        self.pins+=1
        if self.fail=="pin":raise TimeoutError()
        return "pinned"

class CoreTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.p=self.root/w.COVER_PATH;self.p.parent.mkdir();self.p.write_bytes((w.ROOT/w.COVER_PATH).read_bytes())
        photo=hashlib.sha256(self.p.read_bytes()).hexdigest()
        self.env={"WELCOME_MODE":"live","WELCOME_ADMIN_ID":"42","WELCOME_DB":str(self.root/"welcome.sqlite3"),
                  "WELCOME_TG_CHAT_ID":"-1001234567890","WELCOME_TG_PHOTO_SHA256":photo,
                  "WELCOME_OK_PHOTO":w.COVER_PATH,"WELCOME_OK_PHOTO_SHA256":photo}
        for plat in ("tg","vk","ok"):
            self.env["WELCOME_"+plat.upper()+"_ACTION"]="create"
            # Actual admin commands no longer need configured approval hashes.
        self.j=w.Journal(self.env["WELCOME_DB"])
    def spec(self,p="tg"):
        spec=w.load_spec(p,self.env,self.root)
        return replace(spec,approval=spec.fingerprint)
    async def run_cmd(self,cmd,adapters):
        return await w.run_selected(cmd,None,"fake",env=self.env,root=self.root,adapter_factory=lambda p,s:adapters[p],actor_id=42)

    async def test_each_of_four_commands(self):
        for cmd,expected in w.COMMANDS.items():
            env=dict(self.env,WELCOME_DB=str(self.root/(cmd+".sqlite3")))
            adapters={p:MockAdapter() for p in ("tg","vk","ok")}
            rows=await w.run_selected(cmd,None,"fake",env=env,root=self.root,adapter_factory=lambda p,s:adapters[p],actor_id=42)
            self.assertEqual(tuple(r["platform"] for r in rows),expected)
            self.assertTrue(all(r["status"]=="complete" and r["url"] for r in rows))
            self.assertEqual({p:x.writes for p,x in adapters.items()},{p:int(p in expected) for p in adapters})


    async def test_no_per_command_hash_and_config_change_cannot_duplicate(self):
        adapters={p:MockAdapter() for p in ("tg","vk","ok")}
        self.assertFalse(any(k.endswith("_APPROVAL") for k in self.env))
        out=await self.run_cmd("post",adapters)
        self.assertTrue(all(x["status"]=="complete" for x in out))
        env=dict(self.env,WELCOME_VK_PHOTO_REF="photo-236995482_999999999")
        out=await w.run_selected("postvk",None,"fake",env=env,root=self.root,actor_id=42,
                                  adapter_factory=lambda *_:self.fail("no second mutation"))
        self.assertEqual(out[0]["status"],"already_done")
        self.assertEqual(adapters["vk"].writes,1)


    async def test_changed_deployed_template_updates_known_id_without_env_change(self):
        class Verified(MockAdapter):
            async def verify(self,s,r,b,p):
                self.verified_hash="a"*64
                return await super().verify(s,r,b,p)
        adapter=Verified()
        env=dict(self.env)
        rows=await w.run_selected("postok",None,"fake",env=env,root=self.root,actor_id=42,
                                  adapter_factory=lambda *_:adapter)
        self.assertEqual(rows[0]["status"],"complete")
        seen=[];old_text=w.welcome_text
        with patch.object(w,"welcome_text",side_effect=lambda p:old_text(p)+"\nНовая согласованная редакция."):
            rows=await w.run_selected("postok",None,"fake",env=env,root=self.root,actor_id=42,
                     adapter_factory=lambda p,s:(seen.append(s),Verified())[1])
        self.assertEqual(rows[0]["status"],"complete")
        self.assertEqual((seen[0].action,seen[0].old_id,seen[0].old_hash),("edit","123","a"*64))
        self.assertFalse(any(k.endswith("_APPROVAL") for k in env))

    async def test_live_runner_requires_admin_actor_even_if_called_directly(self):
        for actor in (None,41,True,"42"):
            with self.assertRaisesRegex(w.WelcomeError,"admin_command_required"):
                await w.run_selected("post",None,"fake",env=self.env,root=self.root,actor_id=actor,
                                     adapter_factory=lambda *_:self.fail("network"))
        self.assertFalse(self.j.path.exists())

    async def test_one_time_topic_binding_and_protected_review_topic(self):
        env=dict(self.env,WELCOME_TG_CHAT_ID=w.TG_GROUP_ID)
        self.j.register_review(w.TG_GROUP_ID,"354","77")
        bot=NS(send_message=AsyncMock())
        runner=AsyncMock(return_value=[])
        def msg(thread,reply=None):
            return NS(text="/posttg bind",chat=NS(id=int(w.TG_GROUP_ID),type="supergroup"),
                from_user=NS(id=42,is_bot=False),sender_chat=None,message_thread_id=thread,is_topic_message=True,reply_to_message=reply)
        await w.handle_command(msg(77),bot,"posttg",42,"fake",env=env,runner=runner)
        self.assertIsNone(self.j.topic(w.TG_GROUP_ID))
        self.assertIn("protected_review_topic",bot.send_message.await_args.args[1])
        await w.handle_command(msg(123,NS(message_id=354,caption="Отзывы")),bot,"posttg",42,"fake",env=env,runner=runner)
        self.assertIsNone(self.j.topic(w.TG_GROUP_ID))
        await w.handle_command(msg(123),bot,"posttg",42,"fake",env=env,runner=runner)
        self.assertEqual(self.j.topic(w.TG_GROUP_ID),"123")
        runner.assert_not_awaited()
        await w.handle_command(msg(124),bot,"posttg",42,"fake",env=env,runner=runner)
        self.assertEqual(self.j.topic(w.TG_GROUP_ID),"123")
        seen=[];adapter=MockAdapter()
        out=await w.run_selected("posttg",None,"fake",env=env,root=self.root,actor_id=42,
              adapter_factory=lambda p,s:(seen.append(s),adapter)[1])
        self.assertEqual(out[0]["status"],"complete")
        self.assertEqual(seen[0].thread_id,"123");self.assertTrue(seen[0].empty_thread_confirmed)

    async def test_legacy_journal_migration_conservative(self):
        import sqlite3
        from contextlib import closing
        s=self.spec()
        with closing(sqlite3.connect(self.j.path)) as db,db:
            db.execute("CREATE TABLE welcomes(platform TEXT,target TEXT,hash TEXT,state TEXT,remote_id TEXT,detail TEXT,PRIMARY KEY(platform,target,hash))")
            db.execute("INSERT INTO welcomes VALUES (?,?,?,?,?,?)",(s.platform,s.target,"legacy","pending",None,None))
        x=MockAdapter()
        with self.assertRaisesRegex(w.WelcomeError,"prior_operation_requires_review"):await w.deliver(s,self.j,x)
        self.assertEqual(x.writes,0)

    def test_write_only_vk_configuration_no_new_token_or_old_hash(self):
        env=dict(self.env,WELCOME_VK_WRITE_ONLY="1",WELCOME_VK_BASELINE_CONFIRMED="1",WELCOME_VK_ACTION="replace",
            WELCOME_VK_OLD_ID="7",WELCOME_VK_COVER_ATTESTATION=w.VK_PHOTO+":"+w.COVER_SHA256)
        s=w.load_spec("vk",env,self.root)
        self.assertTrue(s.vk_write_only);self.assertEqual(s.old_hash,"")
        env["WELCOME_VK_ACTION"]="edit"
        with self.assertRaisesRegex(w.WelcomeError,"vk_manual_baseline_required"):w.load_spec("vk",env,self.root)

    async def test_partial_failure_then_retry_only_safe_unwritten(self):
        adapters={p:MockAdapter() for p in ("tg","vk","ok")}
        adapters["ok"].fail="preflight"
        rows=await self.run_cmd("post",adapters)
        self.assertEqual([r["status"] for r in rows],["complete","complete","blocked"])
        adapters["ok"].fail=None
        rows=await self.run_cmd("post",adapters)
        self.assertEqual([r["status"] for r in rows],["already_done","already_done","complete"])
        self.assertEqual([adapters[p].writes for p in adapters],[1,1,1])

    async def test_uncertain_write_and_pin_fail_no_replay(self):
        adapters={"tg":MockAdapter("write"),"vk":MockAdapter("pin"),"ok":MockAdapter()}
        rows=await self.run_cmd("post",adapters)
        self.assertEqual([r["status"] for r in rows],["reconciliation_required","reconciliation_required","complete"])
        self.assertIsNone(rows[0]["id"]);self.assertEqual(rows[1]["id"],"123")
        rows=await self.run_cmd("post",adapters)
        self.assertEqual([r["status"] for r in rows],["reconciliation_required","reconciliation_required","already_done"])
        self.assertEqual([adapters[p].writes for p in adapters],[1,1,1])
        self.assertEqual(adapters["vk"].pins,1)

    async def test_readback_failure_has_id_and_blocks(self):
        s=self.spec();x=MockAdapter("readback")
        r=await w.deliver(s,self.j,x)
        self.assertEqual(r["id"],"123");self.assertEqual(r["status"],"reconciliation_required")
        self.assertEqual((await w.deliver(s,self.j,x))["status"],"reconciliation_required")
        self.assertEqual(x.writes,1)

    async def test_concurrent_commands_only_one_write(self):
        s=self.spec();x=MockAdapter()
        out=await asyncio.gather(w.deliver(s,self.j,x),w.deliver(s,self.j,x))
        self.assertEqual(x.writes,1);self.assertEqual(x.pins,1)
        self.assertIn("complete",[r["status"] for r in out])

    async def test_before_dispatch_cancel_allows_safe_retry(self):
        s=self.spec();x=MockAdapter("changed")
        with self.assertRaisesRegex(w.WelcomeError,"remote_changed"):await w.deliver(s,self.j,x)
        self.assertEqual(x.writes,0);self.assertIsNone(self.j.peek(s))
        x.fail=None
        self.assertEqual((await w.deliver(s,self.j,x))["status"],"complete")


    async def test_final_read_failure_cancels_before_dispatch(self):
        spec=self.spec("vk")
        x=MockAdapter()
        x.final_check=AsyncMock(side_effect=w.WelcomeError("vk_cover_read_failed"))
        with self.assertRaisesRegex(w.WelcomeError,"vk_cover_read_failed"):await w.deliver(spec,self.j,x)
        self.assertIsNone(self.j.peek(spec));self.assertEqual(x.writes,0)
        x.final_check=AsyncMock()
        self.assertEqual((await w.deliver(spec,self.j,x))["status"],"complete")

    async def test_new_hash_blocked_without_existing_identity(self):
        s=self.spec();x=MockAdapter();await w.deliver(s,self.j,x)
        nxt=replace(s,text=s.text+"x");nxt=replace(nxt,approval=nxt.fingerprint)
        with self.assertRaisesRegex(w.WelcomeError,"prior_operation_requires_review"):await w.deliver(nxt,self.j,x)
        self.assertEqual(x.writes,1)

    async def test_group_and_content_approval_and_photo_changes(self):
        s=self.spec()
        with self.assertRaisesRegex(w.WelcomeError,"approval_required"):
            await w.deliver(replace(s,target="-1001234567891"),self.j,MockAdapter())
        self.p.write_bytes(b"\xff\xd8\xffdifferent")
        with self.assertRaisesRegex(w.WelcomeError,"approved_cover_changed"):self.spec()

    async def test_off_and_preview_never_instantiate_adapter(self):
        for mode in ("off","preview"):
            env=dict(self.env,WELCOME_MODE=mode)
            rows=await w.run_selected("post",None,"fake",env=env,root=self.root,
                adapter_factory=lambda *_:self.fail("network"))
            self.assertEqual([r["status"] for r in rows],[mode]*3)
        self.assertFalse(Path(self.env["WELCOME_DB"]).exists())

    async def test_authorization_and_help(self):
        bot=NS(send_message=AsyncMock())
        runner=AsyncMock(return_value=[])
        def msg(i,sender=None,is_bot=False):
            return NS(from_user=NS(id=i,is_bot=is_bot) if i else None,sender_chat=sender,chat=NS(type="private"),answer=AsyncMock())
        for m,saved,env in [(msg(41),42,self.env),(msg(42),None,self.env),(msg(42),42,{}),(msg(None),42,self.env),(msg(42,sender=NS(id=42)),42,self.env),(msg(42,is_bot=True),42,self.env)]:
            await w.handle_command(m,bot,"post",saved,"fake",env=env,runner=runner)
        runner.assert_not_awaited();bot.send_message.assert_not_awaited()
        for cmd in w.COMMANDS:
            await w.handle_command(msg(42),bot,cmd,42,"fake",env=self.env,runner=runner)
        self.assertEqual([c.args[0] for c in runner.await_args_list],list(w.COMMANDS))
        await w.handle_command(msg(42),bot,"posthelp",42,"fake",env=self.env,runner=runner)
        self.assertIn("/postok",bot.send_message.await_args.args[1])


    async def test_registered_review_id_cannot_be_edited_or_replaced(self):
        target=self.spec().target
        w.note_review_post(NS(chat=NS(id=int(target)),message_id=88,message_thread_id=12),env=self.env,root=self.root)
        self.assertTrue(self.j.is_review(target,"88"))
        for action in ("edit","replace"):
            s=replace(self.spec(),action=action,old_id="88",old_hash="a"*64)
            s=replace(s,approval=s.fingerprint)
            x=MockAdapter()
            with self.assertRaisesRegex(w.WelcomeError,"protected_review_post"):
                await w.deliver(s,self.j,x)
            self.assertEqual(x.reads,0);self.assertEqual(x.writes,0)
        self.assertFalse(self.j.is_review(target,"123"))
    def test_confirmed_historical_review_id_rejected_by_spec(self):
        env=dict(self.env,WELCOME_TG_CHAT_ID=w.TG_GROUP_ID,WELCOME_TG_ACTION="edit",
                 WELCOME_TG_OLD_ID="354",WELCOME_TG_OLD_HASH="a"*64)
        with self.assertRaisesRegex(w.WelcomeError,"protected_review_post"):
            w.load_spec("tg",env,self.root)

    def test_all_three_bind_same_image_and_reject_other_path(self):
        for platform in w.LABEL:
            spec=self.spec(platform)
            self.assertEqual(spec.photo_hash,w.COVER_SHA256)
            self.assertEqual(Path(spec.photo_path),self.p.resolve())
            self.assertEqual(spec.payload()["cover_source"],w.COVER_PATH)
            env=dict(self.env)
            pre="WELCOME_"+platform.upper()+"_"
            env[pre+"PHOTO"]="logo.jpg"
            with self.assertRaisesRegex(w.WelcomeError,"wrong_approved_cover_path"):
                w.load_spec(platform,env,self.root)
            env[pre+"PHOTO"]=w.COVER_PATH
            env[pre+"ACTION"]="edit"
            env[pre+"OLD_ID"]="7"
            env[pre+"OLD_HASH"]="a"*64
            self.assertEqual(w.load_spec(platform,env,self.root).photo_hash,w.COVER_SHA256)
    def test_text_source_and_telegram_limit(self):
        for platform in w.LABEL:
            txt=w.welcome_text(platform)
            self.assertNotRegex(txt.lower(),r"лиси|лечеб|антипаразит|github\\.io")
            self.assertIn("FOREST10",txt);self.assertIn("500 ₽",txt)
            self.assertIn("Матвей",txt)
        self.assertLessEqual(len(w.welcome_text("tg").encode("utf-16-le"))//2,1024)
        self.assertEqual(w.tg_keyboard().inline_keyboard[0][0].url,w.SITE)

class AdapterTests(unittest.IsolatedAsyncioTestCase):
    def spec(self,p,action="create",old=None,path="",ph=""):
        s=w.Spec(p,{"tg":"-1001234567890","vk":w.VK_OWNER,"ok":w.OK_GROUP}[p],action,
            old["id"] if old else "",ok.digest(old) if old else "",w.welcome_text(p),
            w.VK_PHOTO if p=="vk" else "approved_cover",ph or w.COVER_SHA256,path or str(w.ROOT/w.COVER_PATH),"")
        return replace(s,approval=s.fingerprint)

    async def test_telegram_edit_uses_approved_cover_and_preserves_id_pin(self):
        chat=NS(id=-1001234567890,type="channel",username="ForestFair70")
        old=NS(message_id=7,caption="Добро пожаловать в Forest Fair",text=None,photo=[NS(file_unique_id="photo1")],from_user=None,reply_markup=None,chat=chat)
        chat.pinned_message=old
        s=self.spec("tg","edit",a.tg_projection(old))
        async def edit(**kwargs):
            self.assertEqual(kwargs["message_id"],7)
            media=kwargs["media"]
            self.assertEqual(hashlib.sha256(media.media.data).hexdigest(),w.COVER_SHA256)
            old.caption=media.caption;old.reply_markup=kwargs["reply_markup"]
            old.photo=[NS(file_unique_id="approved_photo",width=1200,height=896)]
            return old
        bot=NS(get_chat=AsyncMock(return_value=chat),get_me=AsyncMock(return_value=NS(id=5)),
            get_chat_member=AsyncMock(return_value=NS(status="administrator",can_post_messages=True,can_edit_messages=True)),
            edit_message_media=AsyncMock(side_effect=edit),send_photo=AsyncMock(),pin_chat_message=AsyncMock())
        with tempfile.TemporaryDirectory() as d:
            r=await w.deliver(s,w.Journal(Path(d)/"j.sqlite"),a.Telegram(bot))
        self.assertEqual(r["status"],"complete");self.assertEqual(r["id"],"7")
        bot.edit_message_media.assert_awaited_once();bot.send_photo.assert_not_awaited();bot.pin_chat_message.assert_not_awaited()


    async def test_forum_review_pin_cannot_be_edited_and_topic_create_preserves_it(self):
        chat=NS(id=-1001234567890,type="supergroup",username="ForestFair70",is_forum=True)
        review=NS(message_id=354,caption="Отзывы гостей Forest Fair",text=None,photo=[NS(file_unique_id="oldphoto")],
                   from_user=NS(id=5),reply_markup=None,chat=chat,message_thread_id=123)
        chat.pinned_message=review
        candidate=self.spec("tg","edit",a.tg_projection(review))
        candidate=replace(candidate,thread_id="123")
        candidate=replace(candidate,approval=candidate.fingerprint)
        bot=NS(get_chat=AsyncMock(return_value=chat),get_me=AsyncMock(return_value=NS(id=5)),
               get_chat_member=AsyncMock(return_value=NS(status="administrator",can_pin_messages=True)),
               edit_message_media=AsyncMock(),send_photo=AsyncMock(),pin_chat_message=AsyncMock())
        with self.assertRaisesRegex(w.WelcomeError,"protected_review_post"):await a.Telegram(bot).preflight(candidate)
        other=replace(candidate,old_id="99",approval="")
        other=replace(other,approval=other.fingerprint)
        with self.assertRaisesRegex(w.WelcomeError,"telegram_welcome_not_visible"):await a.Telegram(bot).preflight(other)
        bot.edit_message_media.assert_not_called()
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/"review_banner.jpg";path.write_bytes((w.ROOT/w.COVER_PATH).read_bytes())
            s=self.spec("tg",path=str(path),ph=hashlib.sha256(path.read_bytes()).hexdigest())
            s=replace(s,thread_id="123",empty_thread_confirmed=True);s=replace(s,approval=s.fingerprint)
            new=NS(message_id=355,chat=chat,caption=s.text,text=None,photo=[NS(file_unique_id="newphoto",width=1200,height=896)],
                from_user=NS(id=5),reply_markup=w.tg_keyboard(),message_thread_id=123)
            async def send(**kw):
                self.assertEqual(kw["message_thread_id"],123)
                self.assertEqual(hashlib.sha256(kw["photo"].data).hexdigest(),w.COVER_SHA256)
                return new
            async def pin(**kw):
                self.assertEqual(kw["message_id"],355);chat.pinned_message=new;return True
            bot.send_photo=AsyncMock(side_effect=send);bot.pin_chat_message=AsyncMock(side_effect=pin)
            r=await w.deliver(s,w.Journal(Path(d)/"j.sqlite"),a.Telegram(bot))
            self.assertEqual(r["status"],"complete")
            self.assertEqual(review.caption,"Отзывы гостей Forest Fair")
            bot.edit_message_media.assert_not_called()

    async def test_vk_edit_preserves_attachment(self):
        old={"id":"7","text":"Добро пожаловать в Forest Fair","attachments":[w.VK_PHOTO],"pinned":True,"can_edit":True}
        s=self.spec("vk","edit",old)
        rows=[{"id":7,"owner_id":int(w.VK_OWNER),"text":"Добро пожаловать в Forest Fair","attachments":[{"type":"photo","photo":{"owner_id":-236995482,"id":457239107}}],"is_pinned":1,"can_edit":1}]
        vk=a.VK(None,"fake")
        async def call(method,**kw):
            if method=="wall.get":return {"count":1,"items":rows}
            if method=="wall.edit":
                self.assertEqual(kw["post_id"],7);self.assertEqual(kw["attachments"],w.VK_PHOTO)
                rows[0]["text"]=kw["message"];return {"post_id":7}
            if method=="wall.getById":return {"items":rows}
            self.fail(method)
        vk.call=AsyncMock(side_effect=call)
        vk.cover_bytes=AsyncMock(return_value=((w.ROOT/w.COVER_PATH).read_bytes(),w.COVER_SIZE))
        with tempfile.TemporaryDirectory() as d:r=await w.deliver(s,w.Journal(Path(d)/"j.sqlite"),vk)
        self.assertEqual(r["status"],"complete")
        self.assertEqual([x.args[0] for x in vk.call.await_args_list].count("wall.edit"),1)

    async def test_vk_replace_without_delete_and_pin(self):
        old={"id":"7","text":"Добро пожаловать в Forest Fair","attachments":[w.VK_PHOTO],"pinned":True,"can_edit":False}
        s=self.spec("vk","replace",old)
        rows=[{"id":7,"owner_id":int(w.VK_OWNER),"text":"Добро пожаловать в Forest Fair","attachments":[{"type":"photo","photo":{"owner_id":-236995482,"id":457239107}}],"is_pinned":1,"can_edit":0}]
        vk=a.VK(None,"fake")
        async def call(method,**kw):
            if method=="wall.get":return {"count":len(rows),"items":rows}
            if method=="wall.post":
                rows.append(dict(rows[0],id=8,text=kw["message"],is_pinned=0));return {"post_id":8}
            if method=="wall.getById":return {"items":[x for x in rows if str(x["id"])==kw["posts"].split("_")[-1]]}
            if method=="wall.pin":
                rows[0]["is_pinned"]=0;rows[1]["is_pinned"]=1;return 1
            self.fail(method)
        vk.call=AsyncMock(side_effect=call)
        vk.cover_bytes=AsyncMock(return_value=((w.ROOT/w.COVER_PATH).read_bytes(),w.COVER_SIZE))
        with tempfile.TemporaryDirectory() as d:r=await w.deliver(s,w.Journal(Path(d)/"j.sqlite"),vk)
        self.assertEqual(r["status"],"complete");self.assertEqual(len(rows),2);self.assertEqual(rows[0]["text"],"Добро пожаловать в Forest Fair")

    async def test_ok_create_and_verified_pin(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/"review_banner.jpg";path.write_bytes((w.ROOT/w.COVER_PATH).read_bytes())
            s=self.spec("ok",path=str(path),ph=hashlib.sha256(path.read_bytes()).hexdigest())
            state={"created":False,"pinned":False}
            async def call(method,**kw):
                if method=="group.getCounters":return {"counters":{"themes":int(state["created"])}}
                if method=="mediatopic.post":
                    self.assertEqual(kw["gid"],w.OK_GROUP)
                    media=json.loads(kw["attachment"])["media"]
                    self.assertEqual(media,[{"type":"text","text":s.text},{"type":"photo","list":[{"id":"photo_token"}]},{"type":"link","url":w.SITE}])
                    state["created"]=True;return "55"
                if method=="mediatopic.getByIds":
                    self.assertEqual(kw["fields"],"media_topic.*,group_photo.*")
                    return {"media_topics":[{"id":"55","owner_ref":"group:"+w.OK_GROUP,"is_on_behalf_of_group":True,
                                             "is_sticky":state["pinned"],"media":[{"type":"text","text":s.text},{"type":"photo","photo_refs":["group_photo:123"]},{"type":"link","url":w.SITE}]}],
                            "stream_response":{"feeds":[{"owner_ref":"group:"+w.OK_GROUP,"topic_ref":"media_topic:55","pin_id":"event"}]}}
                if method=="group.pinGroupFeed":
                    self.assertEqual(kw["pin_id"],"event");state["pinned"]=True;return {"success":True}
                self.fail(method)
            client=NS(settings=NS(group=w.OK_GROUP),photo=AsyncMock(return_value="photo_token"),call=AsyncMock(side_effect=call))
            result=await w.deliver(s,w.Journal(Path(d)/"j.sqlite"),a.OK(client))
            self.assertEqual(result["status"],"complete");self.assertTrue(state["pinned"])
            client.photo.assert_awaited_once_with(s.photo_path,expected_hash=w.COVER_SHA256)


    async def test_vk_legacy_attachment_mismatch_cannot_publish(self):
        s=self.spec("vk")
        vk=a.VK(None,"fake")
        vk.inventory=AsyncMock(return_value={})
        vk.cover_bytes=AsyncMock(return_value=(b"\xff\xd8\xffwrong",w.COVER_SIZE))
        vk.call=AsyncMock()
        with tempfile.TemporaryDirectory() as d:
            journal=w.Journal(Path(d)/"j.sqlite")
            with self.assertRaisesRegex(w.WelcomeError,"vk_cover_not_verified"):
                await w.deliver(s,journal,vk)
            self.assertIsNone(journal.peek(s))
        vk.call.assert_not_awaited()



    async def test_vk_historical_write_only_token_creates_once_and_manual_pin(self):
        s=self.spec("vk")
        s=replace(s,action="replace",old_id="7",vk_write_only=True,vk_baseline_confirmed=True,
                  vk_cover_attestation=w.VK_PHOTO+":"+w.COVER_SHA256)
        s=replace(s,approval=s.fingerprint)
        vk=a.VK(None,"existing-group-token")
        writes=[]
        async def call(method,**kw):
            if method in {"wall.get","wall.getById","photos.getById"}:
                raise w.WelcomeError("vk_user_access_required")
            if method=="wall.post":
                writes.append(kw);return {"post_id":88}
            self.fail(method)
        vk.call=AsyncMock(side_effect=call)
        with tempfile.TemporaryDirectory() as d:
            journal=w.Journal(Path(d)/"j.sqlite")
            r=await w.deliver(s,journal,vk)
            self.assertEqual(r["status"],"published_pin_manual")
            self.assertEqual(r["detail"],"vk_readback_and_pin_manual")
            self.assertEqual(r["id"],"88")
            self.assertEqual((await w.deliver(s,journal,vk))["status"],"already_done")
            self.assertEqual(journal.peek(s)[0],"manual")
        self.assertEqual(writes,[{"owner_id":w.VK_OWNER,"from_group":1,"message":s.text,"attachments":w.VK_PHOTO}])
        self.assertNotIn("wall.pin",[x.args[0] for x in vk.call.await_args_list])

    async def test_vk_write_only_needs_manual_photo_binding_and_never_ignores_mismatch(self):
        s=self.spec("vk")
        s=replace(s,vk_write_only=True,vk_baseline_confirmed=True)
        s=replace(s,approval=s.fingerprint)
        vk=a.VK(None,"fake")
        vk.call=AsyncMock(side_effect=w.WelcomeError("vk_user_access_required"))
        with tempfile.TemporaryDirectory() as d:
            journal=w.Journal(Path(d)/"j.sqlite")
            with self.assertRaisesRegex(w.WelcomeError,"vk_user_access_required"):await w.deliver(s,journal,vk)
            self.assertIsNone(journal.peek(s))
        s=replace(s,vk_cover_attestation=w.VK_PHOTO+":"+w.COVER_SHA256)
        vk.cover_bytes=AsyncMock(return_value=(b"wrong",w.COVER_SIZE))
        with self.assertRaisesRegex(w.WelcomeError,"vk_cover_not_verified"):await vk.verify_cover(s)
        vk.cover_bytes=AsyncMock(side_effect=w.WelcomeError("vk_network"))
        with self.assertRaisesRegex(w.WelcomeError,"vk_network"):await vk.verify_cover(s)

    async def test_vk_write_only_uncertain_write_stays_pending(self):
        s=self.spec("vk");s=replace(s,vk_write_only=True,vk_baseline_confirmed=True,
            vk_cover_attestation=w.VK_PHOTO+":"+w.COVER_SHA256);s=replace(s,approval=s.fingerprint)
        vk=a.VK(None,"fake")
        async def call(method,**kw):
            if method=="wall.post":raise TimeoutError()
            raise w.WelcomeError("vk_user_access_required")
        vk.call=AsyncMock(side_effect=call)
        with tempfile.TemporaryDirectory() as d:
            j=w.Journal(Path(d)/"j.sqlite")
            self.assertEqual((await w.deliver(s,j,vk))["status"],"reconciliation_required")
            self.assertEqual((await w.deliver(s,j,vk))["status"],"reconciliation_required")
        self.assertEqual([x.args[0] for x in vk.call.await_args_list].count("wall.post"),1)

    def test_manual_cover_attestation_exact_bytes(self):
        import welcome_inspect
        d=welcome_inspect.manual_cover_attestation(w.ROOT/w.COVER_PATH,w.VK_PHOTO)
        self.assertEqual(d["assignment"],"WELCOME_VK_COVER_ATTESTATION="+w.VK_PHOTO+":"+w.COVER_SHA256)
        self.assertTrue(d["manual_provenance_requires_owner_confirmation"])

    async def test_vk_invalid_cdn_fails_before_download(self):
        for url in ("http://sun.userapi.com/a.jpg","https://sun.userapi.com.evil.example/a.jpg","https://sun.userapi.com:444/a.jpg","https://user@sun.userapi.com/a.jpg"):
            session=NS(get=AsyncMock())
            vk=a.VK(session,"fake")
            vk.call=AsyncMock(return_value=[{"owner_id":-236995482,"id":457239107,"sizes":[{"width":1200,"height":896,"url":url}]}])
            with self.assertRaisesRegex(w.WelcomeError,"vk_cover_host_unverified"):
                await vk.cover_bytes(w.VK_PHOTO)
            session.get.assert_not_called()

    async def test_vk_derivative_visual_guard_and_resolution(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow optional for recompressed-cover pixel comparison")
        import io
        source=(w.ROOT/w.COVER_PATH).read_bytes()
        s=self.spec("vk")
        vk=a.VK(None,"fake")
        # Wrong image of the same dimensions, even with its hash approved.
        buf=io.BytesIO();Image.new("RGB",w.COVER_SIZE,"blue").save(buf,format="JPEG")
        bad=buf.getvalue()
        s=replace(s,vk_remote_sha256=hashlib.sha256(bad).hexdigest())
        vk.cover_bytes=AsyncMock(return_value=(bad,w.COVER_SIZE))
        with self.assertRaisesRegex(w.WelcomeError,"vk_cover_visual_mismatch"):await vk.verify_cover(s)
        vk.cover_bytes=AsyncMock(return_value=(source,(600,448)))
        with self.assertRaisesRegex(w.WelcomeError,"vk_cover_resolution_mismatch"):await vk.verify_cover(s)
        with Image.open(io.BytesIO(source)) as im:
            buf=io.BytesIO();im.save(buf,format="JPEG",quality=95)
        derivative=buf.getvalue()
        s=replace(s,vk_remote_sha256=hashlib.sha256(derivative).hexdigest())
        vk.cover_bytes=AsyncMock(return_value=(derivative,w.COVER_SIZE))
        self.assertEqual(await vk.verify_cover(s),w.VK_PHOTO)

    def test_vk_missing_comparison_dependency_blocks(self):
        import sys
        with patch.dict(sys.modules,{"PIL":None}):
            with self.assertRaisesRegex(w.WelcomeError,"vk_cover_comparison_dependency_missing"):
                a.compare_cover(b"x",b"y")
    async def test_ok_edit_uploads_approved_cover_not_old_photo(self):
        s=self.spec("ok","edit",{"id":"7","photos":["99"]})
        client=NS(settings=NS(group=w.OK_GROUP),photo=AsyncMock(return_value="approved_token"),
                  call=AsyncMock(return_value="7"))
        obj=a.OK(client)
        payload=await obj.prepare(s,{"photos":["99"]})
        self.assertEqual(payload,{"id":"approved_token"})
        client.photo.assert_awaited_once_with(s.photo_path,expected_hash=w.COVER_SHA256)
        self.assertEqual(await obj.write(s,{"photos":["99"]},payload),"7")
        sent=json.loads(client.call.await_args.kwargs["attachment"])
        self.assertEqual(sent["media"][1]["list"],[{"id":"approved_token"}])
        self.assertEqual(client.call.await_args.args[0],"mediatopic.edit")

    async def test_ok_real_qualified_readback_without_sticky_requires_manual_pin(self):
        spec=self.spec("ok")
        client=NS(settings=NS(group=w.OK_GROUP),call=AsyncMock(return_value={
            "media_topics":[{"id":"55","owner_ref":"group:"+w.OK_GROUP,
                "is_on_behalf_of_group":True,"on_moderation":False,"is_product":False,
                "has_more":False,"media":[{"type":"text","text":spec.text},
                    {"type":"photo","photo_refs":["group_photo:5413485200915"]},
                    {"type":"link","url":w.SITE}]}],
            "entities":{"group_photos":[{"id":"5413485200915","ref":"group_photo:5413485200915"}]}}))
        obj=a.OK(client)
        self.assertEqual(await obj.verify(spec,"55",None,None),"manual")
        self.assertEqual(client.call.await_args.kwargs["fields"],"media_topic.*,group_photo.*")
        self.assertEqual(client.call.await_args.args[0],"mediatopic.getByIds")

    async def test_ok_no_pin_event_requires_manual_and_no_toggle(self):
        spec=self.spec("ok")
        obj=a.OK(NS(settings=NS(group=w.OK_GROUP),call=AsyncMock()))
        obj.get=AsyncMock(return_value=({"text":spec.text,"links":[w.SITE],"group_author":True,"sticky":False,"photos":["1"]},None))
        self.assertEqual(await obj.verify(spec,"1",None,None),"manual")
        self.assertEqual(await obj.pin(spec,"1",None),"manual")
        obj.client.call.assert_not_awaited()
        self.assertNotIn("group.pinGroupFeed",ok.Client.write_methods)
        self.assertIn("group.pinGroupFeed",a.WelcomeOKClient.write_methods)

class BotRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_registered_handler_routes_command_without_registering_identity(self):
        import bot
        msg=NS(text="/postok@ForestFairTomsk_bot")
        with patch.object(bot,"get_saved_id",return_value=42),patch.object(bot,"handle_welcome_command",new_callable=AsyncMock) as handler:
            await bot.cmd_welcome(msg,None)
            handler.assert_awaited_once()
            self.assertEqual(handler.await_args.args[2:4],("postok",42))

    async def test_review_post_send_pin_and_record_stays_independent(self):
        import bot
        sent=NS(chat=NS(id=-1003559781742),message_id=354,message_thread_id=123,pin=AsyncMock())
        msg=NS(from_user=NS(id=42),chat=NS(id=-1003559781742),message_thread_id=123,
               is_topic_message=True,delete=AsyncMock())
        client=NS(send_photo=AsyncMock(return_value=sent),send_message=AsyncMock())
        with patch.object(bot,"check_and_save_manager",new_callable=AsyncMock),patch.object(bot,"get_review_banner_image",return_value="fake-photo"),patch.object(bot,"note_review_post") as record,patch.object(bot,"handle_welcome_command",new_callable=AsyncMock) as welcome:
            await bot.cmd_post_review_header(msg,client)
            client.send_photo.assert_awaited_once()
            self.assertEqual(client.send_photo.await_args.kwargs["caption"],bot.REVIEW_TOPIC_TEXT)
            self.assertEqual(client.send_photo.await_args.kwargs["message_thread_id"],123)
            sent.pin.assert_awaited_once_with(disable_notification=False)
            record.assert_called_once_with(sent)
            welcome.assert_not_awaited();client.send_message.assert_not_awaited()
