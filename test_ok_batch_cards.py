import copy
import json
import tempfile
import time
import unittest
from pathlib import Path

import ok_batch_cards as batch
import ok_market as market
import ok_publisher as pub
from test_ok_publisher import FakeMarket, settings


class BatchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dir=Path(self.temp.name)
        self.cfg,_=settings(self.dir,mode="live",OK_PUBLISHER_GROUP_ID=batch.GROUP)
        self.client=FakeMarket(self.cfg)
        self.client.catalogs=dict(batch.CATALOGS)
        self.ledger=pub.Ledger(self.cfg.db)
        self.manifest=batch.make_manifest()
        self.h=pub.digest(self.manifest)
        self.file=self.dir/"approval.json"
        self.save(self.manifest,self.h)
        ruby=market.load_desired(batch.ROOT, ruby_legacy=True)[0][batch.first.SKU]
        self.client.remote[batch.RUBY_ID]={"title":ruby["title"],"desc":ruby["description"],
            "price":ruby["price"],"url":ruby["url"],"cid":batch.CATALOGS["tea"],"status":"ACTIVE"}
        key=self.ledger.reserve_product(batch.GROUP,batch.first.SKU,0,"a"*64)
        self.ledger.complete_product(key,batch.GROUP,batch.first.SKU,batch.RUBY_ID,pub.digest(ruby),
                                     "ACTIVE",int(time.time())+30*86400,0)
    def save(self,m,h):
        self.file.write_text(json.dumps({"approval_hash":h,"manifest":m},ensure_ascii=False),encoding="utf-8")

    def test_source_page_hash_matches_historical_crlf_but_rejects_content_change(self):
        import hashlib
        page=self.dir/"eol.html"
        raw=b"<p>tea</p>\n<p>weight</p>\n"
        page.write_bytes(raw)
        expected=hashlib.sha256(raw.replace(b"\n",b"\r\n")).hexdigest()
        self.assertEqual(market.source_page_hash(page),expected)
        self.assertEqual(batch.first.bytes_hash(page),expected)
        page.write_bytes(raw.replace(b"\n",b"\r\n"))
        self.assertEqual(market.source_page_hash(page),expected)
        page.write_bytes(raw.replace(b"tea",b"new tea"))
        self.assertNotEqual(market.source_page_hash(page),expected)

    def test_exact_six_and_embedded_real_photos(self):
        self.assertEqual([x["card"]["sku"] for x in self.manifest["cards"]],list(batch.SCOPE))
        self.assertEqual(len(self.manifest["excluded_skus"]),6)
        self.assertNotIn(batch.first.SKU, batch.SCOPE)
        self.assertEqual(set(self.manifest["unavailable_skus"]), {"chanterelle_1","chanterelle_2"})
        for c in self.manifest["cards"]:
            card=c["card"]
            unit="(100 г)" if card["sku"]=="lion_mane_1kg" else "(50 г)"
            self.assertTrue(card["product"]["title"].endswith(unit))
            desc=card["product"]["description"]
            self.assertFalse(market.FORBIDDEN.search(desc))
            next_section="Как заваривать" if card["product"]["category"]=="tea" else "Перед заказом"
            self.assertLess(desc.index("Доступные фасовки"),desc.index(next_section))
        for x in self.manifest["cards"]:
            self.assertEqual(pub.digest(x["card"]),x["card_hash"])
            self.assertEqual(pub.photo_mime(batch.photo_bytes(batch.ROOT,x["card"]))[0],x["card"]["photo_mime"])
        html=batch.render_html(batch.ROOT,self.manifest,self.h)
        self.assertEqual(html.count('<article class="card">'),6)
        self.assertEqual(html.count('src="data:image/png;base64,'),4)
        self.assertEqual(html.count('src="data:image/jpeg;base64,'),2)
        self.assertIn(self.h,html)
        for x in self.manifest["cards"]:
            self.assertIn(x["card_hash"],html)

    def test_forged_card_and_batch_hash_blocked(self):
        self.assertEqual(batch.approved_current(batch.ROOT,self.h,self.file),self.manifest)
        m=copy.deepcopy(self.manifest)
        m["cards"][0]["card"]["product"]["price"]+=1
        self.save(m,pub.digest(m))
        with self.assertRaisesRegex(pub.OKError,"batch_card_hash_changed"):
            batch.approved_current(batch.ROOT,pub.digest(m),self.file)
        m["cards"][0]["card_hash"]=pub.digest(m["cards"][0]["card"])
        self.save(m,pub.digest(m))
        with self.assertRaisesRegex(pub.OKError,"batch_source_changed"):
            batch.approved_current(batch.ROOT,pub.digest(m),self.file)

    def test_dynamic_pack_prices_and_source_disagreement(self):
        sku="puer_tea"
        for name in ("index.htm","index.html"):
            (self.dir/name).write_text('{id:"puer_tea", presets:[50,100,357],category:"tea"}',encoding="utf-8")
        info={"basePrice":601,"baseGrams":50,"minGrams":50}
        from cart import round_ratio
        self.assertEqual(market.batch_pack_options(self.dir,sku,info)[2]["price"],round_ratio(601*357,50))
        (self.dir/"index.html").write_text('{id:"puer_tea", presets:[50,100],category:"tea"}',encoding="utf-8")
        with self.assertRaisesRegex(pub.OKError,"batch_presets_sources_disagree"):
            market.batch_pack_options(self.dir,sku,info)

    async def test_online_plan_reads_only_and_conflict_stops(self):
        plan=await batch.checked_plan(self.client,self.ledger,batch.ROOT,self.manifest)
        self.assertEqual({r["sku"] for r in plan["rows"]},set(batch.SCOPE))
        self.assertTrue(all(r["action"]=="create" for r in plan["rows"]))
        self.assertFalse(any(m in pub.WRITE for m in self.client.calls))
        card=self.manifest["cards"][0]["card"]
        self.client.remote["999"]={"title":card["product"]["title"],"desc":card["product"]["description"],
            "price":card["product"]["price"],"url":card["product"]["url"],"cid":card["catalog_id"],"status":"ACTIVE"}
        with self.assertRaisesRegex(pub.OKError,"batch_inventory_changed"):
            await batch.checked_plan(self.client,self.ledger,batch.ROOT,self.manifest)

    async def test_mock_batch_create_six_once_and_no_replay(self):
        out=await batch.publish_approved(self.client,self.ledger,batch.ROOT,self.h,self.file)
        self.assertEqual(out,list(batch.SCOPE))
        self.assertEqual(self.client.calls.count("market.add"),6)
        self.assertNotIn("market.edit",self.client.calls)
        self.assertEqual(len(self.client.remote),7)
        with self.assertRaisesRegex(pub.OKError,"batch_existing_ledger_requires_review"):
            await batch.publish_approved(self.client,self.ledger,batch.ROOT,self.h,self.file)
        self.assertEqual(self.client.calls.count("market.add"),6)

    async def test_failed_write_stops_batch_and_keeps_pending(self):
        self.client.failure="market.add"
        with self.assertRaisesRegex(pub.OKError,"network"):
            await batch.publish_approved(self.client,self.ledger,batch.ROOT,self.h,self.file)
        self.assertEqual(self.client.calls.count("market.add"),1)
        self.assertEqual(market.pending_skus(self.ledger,batch.GROUP,{}),{batch.SCOPE[0]})
        with self.assertRaises(pub.OKError):
            await batch.publish_approved(self.client,self.ledger,batch.ROOT,self.h,self.file)
        self.assertEqual(self.client.calls.count("market.add"),1)


    def test_previous_batch_scope_is_invalid(self):
        old=copy.deepcopy(self.manifest)
        old["schema"]="forest-fair-ok-batch/v1"
        old["scope"]+=["chanterelle_1","chanterelle_2"]
        oldh=pub.digest(old)
        self.save(old,oldh)
        with self.assertRaisesRegex(pub.OKError,"batch_approval_changed"):
            batch.approved_current(batch.ROOT,oldh,self.file)

    def test_ruby_edit_preserves_identity_and_existing_photo(self):
        old=batch.first.make_manifest(batch.ROOT, ruby_legacy=True)
        p=old["product"]
        remote={"owner_ref":"group:"+batch.GROUP,"status":"ACTIVE","moderation":False,
               "catalogs":[batch.CATALOGS["tea"]],"url":p["url"],"price":"1000",
               "text":[p["title"],p["description"]],"photo_count":1,"photo_ids":["5413476871443"],"lifetime":30}
        card=batch.ruby_update_manifest(batch.ROOT,remote)
        self.assertEqual(card["remote_id"],batch.RUBY_ID)
        self.assertEqual(card["product"]["title"],p["title"]+" (50 г)")
        self.assertLess(card["product"]["description"].index("Доступная фасовка"),card["product"]["description"].index("Как заваривать"))
        self.assertEqual(card["attachment"]["media"][2]["list"],[{"existing_photo_id":"5413476871443","group":True}])
        self.assertEqual(pub.digest(batch.first.make_manifest(batch.ROOT, ruby_legacy=True)),batch.RUBY_HASH)
        self.assertNotEqual(pub.digest(card),batch.RUBY_HASH)
        self.assertEqual(card["product"],market.load_desired(batch.ROOT)[0][batch.first.SKU])
        remote["price"]="999"
        with self.assertRaisesRegex(pub.OKError,"ruby_update_remote_changed"):
            batch.ruby_update_manifest(batch.ROOT,remote)


    def test_combined_wholesale_offer_and_herbs(self):
        cards={e["card"]["sku"]:e["card"] for e in self.manifest["cards"]}
        self.assertEqual(self.manifest["combined_skus"],{"lion_mane":"lion_mane_1kg"})
        self.assertNotIn("lion_mane",cards)
        lion=cards["lion_mane_1kg"]
        self.assertEqual(lion["catalog_id"],batch.CATALOGS["mushrooms"])
        self.assertEqual(lion["product"]["price"],500)
        self.assertEqual(lion["combined_offer"]["pack_options"],[{"grams":10000,"price":25000},{"grams":20000,"price":50000},{"grams":50000,"price":125000}])
        self.assertIn(lion["combined_offer"]["url"],lion["product"]["description"])
        self.assertEqual(cards["taiga_herbs"]["catalog_id"],batch.CATALOGS["herbs"])
        self.assertEqual(cards["taiga_herbs"]["product"]["price"],650)
        self.assertIn("Уточните состав",cards["taiga_herbs"]["product"]["description"])
        for sku in ("lion_mane_1kg","taiga_herbs"):
            self.assertNotRegex(cards[sku]["product"]["description"].lower(),r"лечеб|ноотроп|антипаразит|памяти|нейрогенез")

    def test_old_four_card_scope_rejected(self):
        old=copy.deepcopy(self.manifest)
        old["schema"]="forest-fair-ok-batch/v2"
        old["scope"]=old["scope"][:4]
        old["cards"]=old["cards"][:4]
        h=pub.digest(old)
        self.save(old,h)
        with self.assertRaisesRegex(pub.OKError,"batch_approval_changed"):
            batch.approved_current(batch.ROOT,h,self.file)
