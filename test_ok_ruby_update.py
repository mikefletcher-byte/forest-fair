import copy
import functools
import json
from unittest.mock import patch
import tempfile
import time
import unittest
from pathlib import Path
import ok_ruby_update as edit
import ok_batch_cards as batch
import ok_publisher as pub
import ok_market as market
from test_ok_publisher import FakeMarket, settings

class RubyMarket(FakeMarket):
    async def photo(self,*args,**kwargs):
        raise AssertionError("no upload permitted")
    async def call(self,method,**params):
        if method=="market.edit":
            import json
            assert params["product_id"]==batch.RUBY_ID
            assert json.loads(params["attachment"])["media"][2]["list"]==[{"existing_photo_id":"5413476871443","group":True}]
        result=await super().call(method,**params)
        if method=="market.getByIds":
            for item in result["products"]:
                if item["id"]==batch.RUBY_ID:
                    item["media"][2]["photo_infos"]=[{"photo_id":"5413476871443"}]
                    if params["product_ids"]==batch.RUBY_ID:
                        item["media"].append({"type":"catalog","catalog_refs":["catalog:"+batch.CATALOGS["tea"]]})
        return result

class EditTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        cfg,_=settings(Path(self.temp.name),mode="live",OK_PUBLISHER_GROUP_ID=batch.GROUP)
        self.client=RubyMarket(cfg)
        self.client.catalogs=dict(batch.CATALOGS)
        self.ledger=pub.Ledger(cfg.db)
        manifest=batch.make_manifest()
        self.assertEqual(pub.digest(manifest),edit.BATCH_HASH)
        # CI has no owner's local approval files. Build isolated mock fixtures,
        # but verify the historical approved digests before using them.
        approval=Path(self.temp.name)/"batch.json"
        approval.write_text(json.dumps({"approval_hash":edit.BATCH_HASH,"manifest":manifest},ensure_ascii=False),encoding="utf-8")
        original=batch.approved_current
        override=patch.object(batch,"approved_current",functools.partial(original,approval_file=approval))
        override.start()
        self.addCleanup(override.stop)
        cards=[batch.first.make_manifest(batch.ROOT, ruby_legacy=True)]+[v["card"] for v in manifest["cards"]]
        for i,c in enumerate(cards):
            rid=batch.RUBY_ID if i==0 else str(100+i)
            p=c["product"]
            self.client.remote[rid]={"title":p["title"],"desc":p["description"],"price":p["price"],"url":p["url"],"cid":c["catalog_id"],"status":"ACTIVE"}
            key=self.ledger.reserve_product(batch.GROUP,c["sku"],0,"a"*64)
            self.ledger.complete_product(key,batch.GROUP,c["sku"],rid,pub.digest(p),"ACTIVE",int(time.time())+30*86400,0)
    async def asyncSetUp(self):
        _, remote=await market.snapshot(self.client,self.ledger.products(batch.GROUP))
        manifest=batch.ruby_update_manifest(batch.ROOT,remote[edit.RID])
        self.assertEqual(pub.digest(manifest),edit.HASH)
        approval=Path(self.temp.name)/"ruby.json"
        approval.write_text(json.dumps({"approval_hash":edit.HASH,"manifest":manifest},ensure_ascii=False),encoding="utf-8")
        override=patch.object(batch,"RUBY_UPDATE_FILE",approval)
        override.start()
        self.addCleanup(override.stop)

    async def test_exact_edit_and_no_replay(self):
        self.assertTrue((await edit.update(self.client,self.ledger,batch.ROOT))["checked"])
        self.assertFalse(any(m in pub.WRITE for m in self.client.calls))
        self.assertTrue((await edit.update(self.client,self.ledger,batch.ROOT,live=True))["updated"])
        self.assertEqual(self.client.calls.count("market.edit"),1)
        self.assertNotIn("market.add",self.client.calls)
        self.assertEqual(self.ledger.products(batch.GROUP)[edit.SKU]["revision"],2)
        with self.assertRaises(pub.OKError):
            await edit.update(self.client,self.ledger,batch.ROOT,live=True)
        self.assertEqual(self.client.calls.count("market.edit"),1)
    async def test_unknown_write_stays_pending(self):
        self.client.failure="market.edit"
        with self.assertRaises(pub.OKError):
            await edit.update(self.client,self.ledger,batch.ROOT,live=True)
        self.assertEqual(market.pending_skus(self.ledger,batch.GROUP,{}),{edit.SKU})
        with self.assertRaises(pub.OKError):
            await edit.update(self.client,self.ledger,batch.ROOT,live=True)
        self.assertEqual(self.client.calls.count("market.edit"),1)
    async def test_changed_remote_blocks(self):
        self.client.remote[edit.RID]["price"]=999
        with self.assertRaises(pub.OKError):
            await edit.update(self.client,self.ledger,batch.ROOT,live=True)
        self.assertNotIn("market.edit",self.client.calls)
