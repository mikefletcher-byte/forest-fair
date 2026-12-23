import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import ok_first_card as first
import ok_market as market
import ok_publisher as pub
from test_ok_publisher import FakeMarket, settings


class FirstCardTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        order=json.loads((pub.ROOT/"order_catalog.json").read_text(encoding="utf-8"))
        (self.root/"order_catalog.json").write_text(json.dumps({first.SKU:order[first.SKU]}),encoding="utf-8")
        for filename in (first.PAGE,first.PHOTOPATH):
            f=self.root/filename
            f.parent.mkdir(parents=True,exist_ok=True)
            shutil.copyfile(pub.ROOT/filename,f)
        # Small fixture derived from actual storefront presets rather than copying embedded images.
        fragment='const catalog=[{id:"gaba_tea", presets:'+json.dumps(market.ruby_presets(pub.ROOT))+', category:"tea"}];'
        for name in ("index.htm","index.html"):
            (self.root/name).write_text(fragment,encoding="utf-8")
        self.manifest=self.root/"approval.json"
        self.preview=self.root/"preview.html"
        self.approved=first.prepare(self.root,self.manifest,self.preview)
        cfg,_=settings(self.root,mode="live",**{"OK_PUBLISHER_GROUP_ID":first.GROUP})
        self.client=FakeMarket(cfg)
        self.client.catalogs["tea"]=first.CATALOG
        self.ledger=pub.Ledger(cfg.db)

    async def publish(self,approval=None):
        return await first.publish_one(self.client,self.ledger,self.root,approval or self.approved,self.manifest)

    def test_preview_embeds_exact_photo_and_manifest(self):
        import base64,re
        page=self.preview.read_text(encoding="utf-8")
        match=re.search(r'src="data:image/jpeg;base64,([^"]+)"',page)
        self.assertIsNotNone(match)
        self.assertEqual(base64.b64decode(match[1]),(self.root/first.PHOTOPATH).read_bytes())
        m=first.approved_current(self.root,self.approved,self.manifest)
        self.assertEqual(m["product"]["price"],1000)
        self.assertEqual(m["weight_g"],50)
        self.assertEqual(m["catalog_id"],first.CATALOG)
        self.assertIn("Барx".replace("x","хат"),page)
        self.assertIn(m["product"]["url"],page)
        self.assertFalse(self.ledger.path.exists())

    async def test_unapproved_or_changed_source_never_contacts_api(self):
        with self.assertRaisesRegex(pub.OKError,"approved_card_changed"):
            await self.publish("a"*64)
        self.assertEqual(self.client.calls,[])
        (self.root/first.PHOTOPATH).write_bytes(b"fixture-changed")
        with self.assertRaisesRegex(pub.OKError,"approved_card_changed"):
            await self.publish()
        self.assertEqual(self.client.calls,[])

    async def test_wrong_group_or_catalog_stops_before_upload(self):
        self.client.settings.group="999"
        with self.assertRaisesRegex(pub.OKError,"canary_wrong_group_or_mode"):
            await self.publish()
        self.assertEqual(self.client.calls,[])
        self.client.settings.group=first.GROUP
        self.client.catalogs["tea"]="123"
        with self.assertRaisesRegex(pub.OKError,"canary_catalog_mismatch"):
            await self.publish()
        self.assertNotIn("market.add",self.client.calls)

    async def test_preexisting_url_not_adopted_or_edited(self):
        p=first.make_manifest(self.root)["product"]
        self.client.remote["100"]={"title":p["title"],"desc":p["description"],"price":p["price"],
                                    "url":p["url"],"cid":first.CATALOG,"status":"ACTIVE"}
        with self.assertRaisesRegex(pub.OKError,"canary_not_unique_create"):
            await self.publish()
        self.assertNotIn("market.add",self.client.calls)
        self.assertNotIn("market.edit",self.client.calls)

    async def test_exact_create_then_verify_and_never_repeat(self):
        result=await self.publish()
        self.assertEqual(result["status"],"created_and_verified")
        self.assertEqual(result["product_id"],"100")
        self.assertEqual(self.client.calls.count("market.add"),1)
        p=first.make_manifest(self.root)["product"]
        self.assertEqual(self.client.remote["100"]["desc"],p["description"])
        self.assertEqual(self.client.remote["100"]["cid"],first.CATALOG)
        with self.assertRaisesRegex(pub.OKError,"canary_already_known_or_pending"):
            await self.publish()
        self.assertEqual(self.client.calls.count("market.add"),1)

    async def test_unknown_add_result_stays_pending_and_no_repeat(self):
        self.client.failure="market.add"
        with self.assertRaisesRegex(pub.OKError,"network"):
            await self.publish()
        self.assertEqual(market.pending_skus(self.ledger,first.GROUP,{}),{first.SKU})
        self.client.failure=None
        with self.assertRaisesRegex(pub.OKError,"canary_already_known_or_pending"):
            await self.publish()
        self.assertEqual(self.client.calls.count("market.add"),1)

    async def test_readback_failure_does_not_repeat_acknowledged_create(self):
        with patch.object(first,"verify_created",side_effect=pub.OKError("unknown_product_details")):
            result=await self.publish()
        self.assertEqual(result["status"],"create_acknowledged_readback_unverified")
        self.assertEqual(result["product_id"],"100")
        with self.assertRaisesRegex(pub.OKError,"canary_already_known_or_pending"):
            await self.publish()
        self.assertEqual(self.client.calls.count("market.add"),1)

    async def test_wrapper_rejects_other_mutations_and_payload(self):
        m=first.approved_current(self.root,self.approved,self.manifest)
        c=first.FirstCardClient(self.client,self.root,m,self.approved,self.manifest)
        for method in ("market.edit","market.setStatus","market.delete","mediatopic.post","photosV2.getUploadUrl"):
            with self.assertRaisesRegex(pub.OKError,"canary_write_forbidden"):
                await c.call(method)
        with self.assertRaisesRegex(pub.OKError,"canary_payload_not_approved"):
            await c.call("market.add",gid=first.GROUP,type="GROUP_PRODUCT",catalog_ids=first.CATALOG,attachment="{}")
        self.assertEqual(self.client.calls,[])

    async def test_source_changes_during_photo_upload_stops_create(self):
        original=self.client.photo
        async def change(path,**kwargs):
            result=await original(path,**kwargs)
            data=json.loads((self.root/"order_catalog.json").read_text(encoding="utf-8"))
            data[first.SKU]["basePrice"]=1100
            (self.root/"order_catalog.json").write_text(json.dumps(data),encoding="utf-8")
            return result
        self.client.photo=change
        with self.assertRaises(pub.OKError):
            await self.publish()
        self.assertNotIn("market.add",self.client.calls)


    async def test_exact_token_payload_and_one_dispatch(self):
        m=first.approved_current(self.root,self.approved,self.manifest)
        c=first.FirstCardClient(self.client,self.root,m,self.approved,self.manifest)
        token=await c.photo(self.root/first.PHOTOPATH,expected_hash=m["product"]["photos"][0]["sha256"])
        with self.assertRaisesRegex(pub.OKError,"canary_photo_not_approved"):
            await c.photo(self.root/first.PHOTOPATH,expected_hash=m["product"]["photos"][0]["sha256"])
        valid=first.attachment_for(m["product"],token)
        bad=first.attachment_for(m["product"],token)
        bad["media"][-1]["price"]+=1
        params={"gid":first.GROUP,"type":"GROUP_PRODUCT","catalog_ids":first.CATALOG,"attachment":pub.compact(bad)}
        with self.assertRaisesRegex(pub.OKError,"canary_payload_not_approved"):
            await c.call("market.add",**params)
        params["attachment"]=pub.compact(valid)
        params["catalog_ids"]="999"
        with self.assertRaisesRegex(pub.OKError,"canary_payload_not_approved"):
            await c.call("market.add",**params)
        params["catalog_ids"]=first.CATALOG
        self.assertTrue((await c.call("market.add",**params))["success"])
        with self.assertRaisesRegex(pub.OKError,"canary_write_forbidden"):
            await c.call("market.add",**params)
        self.assertEqual(self.client.calls.count("market.add"),1)

    async def test_actual_readback_mismatch_is_not_success(self):
        original=self.client.call
        async def change(method,**params):
            result=await original(method,**params)
            if method=="market.add":
                self.client.remote[result["product_id"]]["price"]=999
            return result
        self.client.call=change
        result=await self.publish()
        self.assertEqual(result["status"],"create_acknowledged_readback_unverified")
        self.assertEqual(result["reason"],"canary_readback_mismatch")
        self.assertEqual(self.client.calls.count("market.add"),1)
        with self.assertRaisesRegex(pub.OKError,"canary_already_known_or_pending"):
            await self.publish()


    def test_description_prices_and_pack_options_follow_source(self):
        old=first.approved_current(self.root,self.approved,self.manifest)
        order=json.loads((self.root/"order_catalog.json").read_text(encoding="utf-8"))
        order[first.SKU]["basePrice"]=1234
        (self.root/"order_catalog.json").write_text(json.dumps(order),encoding="utf-8")
        for name in ("index.htm","index.html"):
            (self.root/name).write_text('const data=[{id:"gaba_tea",presets:[50,75,150],category:"tea"}];',encoding="utf-8")
        p,_=market.load_desired(self.root)
        options=market.ruby_pack_options(self.root,order[first.SKU])
        self.assertEqual(options,[{"grams":50,"price":1234},{"grams":75,"price":1851},{"grams":150,"price":3702}])
        self.assertIn("• 75 г - 1 851 ₽",p[first.SKU]["description"])
        self.assertIn("• 150 г - 3 702 ₽",p[first.SKU]["description"])
        self.assertNotIn("200 г",p[first.SKU]["description"])
        self.assertNotEqual(p[first.SKU]["description"],old["product"]["description"])
        # JSON-LD stale price is deliberately not approved by the canary.
        with self.assertRaisesRegex(pub.OKError,"canary_storefront_mismatch"):
            first.make_manifest(self.root)

    def test_presets_mismatch_and_plain_unicode_payload(self):
        m=first.approved_current(self.root,self.approved,self.manifest)
        p=m["product"]
        self.assertEqual(m["pack_options"],market.ruby_pack_options(self.root,json.loads((self.root/"order_catalog.json").read_text(encoding="utf-8"))[first.SKU]))
        self.assertNotIn("**",p["description"])
        self.assertNotIn("__",p["description"])
        self.assertNotIn("<",p["description"])
        for emoji in ("🍃","📦","🚚","🌿","•"):
            self.assertIn(emoji,p["description"])
        self.assertEqual(json.loads(pub.compact(first.attachment_for(p,"FAKE")) .encode("utf-8").decode("utf-8"))["media"][1]["text"],p["description"])
        self.assertEqual(m["product"],market.load_desired(self.root)[0][first.SKU])
        (self.root/"index.html").write_text('const data=[{id:"gaba_tea",presets:[50,150],category:"tea"}];',encoding="utf-8")
        with self.assertRaisesRegex(pub.OKError,"ruby_presets_sources_disagree"):
            market.load_desired(self.root)

if __name__=="__main__":
    unittest.main()
