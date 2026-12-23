"""Single approved Ruby edit. No upload, no create, no automatic retry."""
import argparse
import asyncio
import json
from contextlib import closing
from pathlib import Path
import time
import aiohttp
import ok_batch_cards as batch
import ok_market as market
import ok_publisher as pub

HASH = "61732fc3542e27a1a64c634090d17852e9cf3acbb31489a2899275cb4c82fac7"
BATCH_HASH = "5a8f47c3a6e9929484fea5b346b9ce7dc2505805632ccb32a1cbe2c6a0d1b13e"
SKU, GROUP, RID = batch.first.SKU, batch.GROUP, batch.RUBY_ID

async def update(client, ledger, root, *, live=False):
    if client.settings.group != GROUP or (live and not client.allow_write):
        raise pub.OKError("ruby_wrong_group_or_mode")
    manifest = batch.approved_current(root, BATCH_HASH)
    await batch.checked_plan(client, ledger, root, manifest, completed=batch.SCOPE)
    known = ledger.products(GROUP)
    catalogs, remote = await market.snapshot(client, known)
    old = remote[RID]
    new = batch.ruby_update_manifest(root, old)
    stored = json.loads(batch.RUBY_UPDATE_FILE.read_text(encoding="utf-8"), object_pairs_hook=market.unique_json_pairs)
    if stored != {"approval_hash":HASH,"manifest":new} or pub.digest(new) != HASH:
        raise pub.OKError("ruby_approval_changed")
    if not live:
        return {"checked":True,"hash":HASH,"id":RID,"photo_id":new["existing_photo_id"]}
    gate = "sync-lock:"+GROUP
    with closing(ledger.connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM operations WHERE key=?", (gate,)).fetchone():
            raise pub.OKError("sync_locked")
        db.execute("INSERT INTO operations VALUES (?, 'pending', NULL, ?)", (gate,int(time.time())))
    key = None
    dispatched = False
    try:
        # Validate all approved cards and current sources again under the writer lock.
        await batch.checked_plan(client, ledger, root, manifest, completed=batch.SCOPE)
        if ledger.products(GROUP) != known or batch.approved_current(root,BATCH_HASH) != manifest:
            raise pub.OKError("ruby_state_changed")
        current_catalogs, current = await market.snapshot(client, known)
        if current_catalogs != catalogs or batch.ruby_update_manifest(root,current[RID]) != new:
            raise pub.OKError("ruby_state_changed")
        revision=known[SKU]["revision"]
        key=ledger.reserve_product(GROUP,SKU,revision,HASH)
        if key is None:
            raise pub.OKError("ruby_duplicate_or_pending")
        # OK's multi-ID response can omit catalog_refs; the separately verified
        # catalog membership is authoritative and must match the single-ID value.
        expected = dict(old)
        expected.setdefault("catalog_refs", sorted(old["catalogs"]))
        await market.verify_before_existing_write(client,GROUP,RID,expected)
        if batch.approved_current(root,BATCH_HASH) != manifest:
            raise pub.OKError("ruby_source_changed")
        dispatched=True
        response=await client.call("market.edit",product_id=RID,catalog_ids=new["catalog_id"],attachment=pub.compact(new["attachment"]))
        if not isinstance(response,dict) or response.get("success") is not True or str(response.get("product_id")) != RID:
            raise pub.OKError("ruby_edit_unconfirmed")
        final_catalogs, final = await market.snapshot(client,known)
        if (final_catalogs!=catalogs or set(final)!=set(remote) or not batch.matches_card(final[RID],new)
                or final[RID]["photo_ids"]!=[new["existing_photo_id"]]):
            raise pub.OKError("ruby_readback_mismatch")
        for entry in manifest["cards"]:
            c=entry["card"]; other=known[c["sku"]]["remote_id"]
            if not batch.matches_card(final[other],c):
                raise pub.OKError("batch_readback_mismatch")
        ledger.complete_product(key,GROUP,SKU,RID,pub.digest(new["product"]),"ACTIVE",
                                known[SKU]["estimated_expires_at"],revision)
        return {"updated":True,"hash":HASH,"id":RID,"photo_id":new["existing_photo_id"],"status":final[RID]["status"],"moderation":final[RID]["moderation"]}
    except BaseException:
        if key and not dispatched:
            ledger.cancel_product_before_write(key)
        raise
    finally:
        with closing(ledger.connect()) as db, db:
            db.execute("DELETE FROM operations WHERE key=?", (gate,))

async def run(live):
    from local_secret_store import load_ok_profile
    v=load_ok_profile()
    s=pub.Settings({"OK_PUBLISHER_MODE":"live" if live else "dry-run","OK_PUBLISHER_GROUP_ID":GROUP,
        "OK_PUBLISHER_APPLICATION_KEY":v["application_key"],"OK_PUBLISHER_ACCESS_TOKEN":v["access_token"],
        "OK_PUBLISHER_APPLICATION_SECRET":v["application_secret_key"],"OK_PUBLISHER_DB":str(batch.ROOT/"ok_publisher.sqlite3")})
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25,connect=8),trust_env=False) as session:
        return await update(pub.Client(session,s,allow_write=live),pub.Ledger(s.db),batch.ROOT,live=live)

if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--edit-approved",choices=[HASH])
    args=parser.parse_args()
    try:
        print(json.dumps(asyncio.run(run(bool(args.edit_approved))),ensure_ascii=False))
    except pub.OKError as e:
        print(json.dumps({"stopped_no_retry":True,"reason":e.kind,"code":e.code}));raise SystemExit(2) from None
    except Exception as e:
        print(json.dumps({"stopped_no_retry":True,"reason":type(e).__name__}));raise SystemExit(2) from None
