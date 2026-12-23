"""Six-card local preview and explicit approval. Default/prepare never writes OK."""
import argparse
import asyncio
import base64
import hashlib
import html
import json
import re
from pathlib import Path
from datetime import datetime

import aiohttp
import ok_market as market
import ok_publisher as pub
import ok_first_card as first

ROOT, BASE, GROUP = first.ROOT, first.BASE, first.GROUP
SCOPE = ("gaba_topaz", "gaba_diamond", "puer_tea", "puer_xiatuo", "lion_mane_1kg", "taiga_herbs")
STOCK_HOLD = market.OWNER_STOCK_HOLD
CATALOGS = {"tea": "159274639854355", "mushrooms": "159274640247571", "herbs": "159274640575251"}
RUBY_ID = "159300209576723"
RUBY_HASH = "f95792445732bb506d82cc48357ef8411adf4b16d891da38e7a8c6c2765751d5"
APPROVAL_FILE = BASE / "OK_BATCH_APPROVAL.json"
PREVIEW_FILE = BASE / "OK_BATCH_PREVIEW.html"
DRY_RUN_FILE = BASE / "OK_BATCH_DRY_RUN.json"


def make_manifest(root=ROOT):
    root = Path(root).resolve()
    desired, excluded = market.load_desired(root)
    if (set(desired) != set(SCOPE) | {first.SKU} | STOCK_HOLD or set(market.BATCH_COPY) != set(SCOPE) | STOCK_HOLD
            or any(desired[sku]["available"] for sku in STOCK_HOLD)):
        raise pub.OKError("batch_scope_changed")
    if pub.digest(first.make_manifest(root, ruby_legacy=True)) != RUBY_HASH:
        raise pub.OKError("batch_ruby_changed")
    order = json.loads((root / "order_catalog.json").read_text(encoding="utf-8"), object_pairs_hook=market.unique_json_pairs)
    cards = []
    for sku in SCOPE:
        p = desired[sku]
        info = order[sku]
        copy = market.BATCH_COPY[sku]
        page = root / "products" / copy["path"] / "index.html"
        parser = market.ProductPage()
        parser.feed(page.read_text(encoding="utf-8"))
        data = json.loads("".join(parser.ld), object_pairs_hook=market.unique_json_pairs)
        matches = [x for x in (data if isinstance(data, list) else [data])
                   if isinstance(x, dict) and x.get("@type") == "Product" and x.get("sku") == sku]
        if len(matches) != 1:
            raise pub.OKError("batch_storefront_mismatch")
        item = matches[0]
        offer, grams = item["offers"], info["baseGrams"]
        spec = offer["priceSpecification"]
        if (p["url"] != market.batch_product_url(sku) or item["name"] + " (" + market.display_weight(grams) + ")" != p["title"] or not p["available"]
                or not market.price_equal(offer["price"], p["price"]) or not market.price_equal(spec["price"], p["price"])
                or offer["priceCurrency"] != "RUB" or spec["priceCurrency"] != "RUB"
                or offer["availability"] != "https://schema.org/InStock"
                or spec["referenceQuantity"] != {"@type":"QuantitativeValue","value":grams,"unitCode":"GRM"}
                or offer["url"] != p["url"] or p["lifetime"] != 30 or len(p["photos"]) != 1):
            raise pub.OKError("batch_storefront_mismatch")
        if p["description"] != market.batch_description(root, sku, info, " ".join(" ".join(parser.lead).split())):
            raise pub.OKError("batch_description_mismatch")
        photo = (root / p["photos"][0]["relative"]).read_bytes()
        if hashlib.sha256(photo).hexdigest() != p["photos"][0]["sha256"]:
            raise pub.OKError("batch_photo_changed")
        mime, _ = pub.photo_mime(photo)
        card = {"schema": "forest-fair-ok-card/v1", "photo_mime": mime, "sku": sku, "group_id": GROUP,
                "catalog_id": CATALOGS[p["category"]], "catalog_name": market.CATALOG_NAMES[p["category"]],
                "product": p, "weight_g": grams, "pack_options": market.batch_pack_options(root, sku, info),
                "source_order_entry_hash": pub.digest(info), "source_page_sha256": first.bytes_hash(page),
                "currency": "RUB", "api_type": "GROUP_PRODUCT"}
        if sku == "lion_mane_1kg":
            card["combined_offer"] = market.lion_wholesale_offer(root)
        cards.append({"card_hash": pub.digest(card), "card": card})
    if len({market.product_identity(c["card"]["product"]["url"]) for c in cards}) != len(SCOPE):
        raise pub.OKError("batch_duplicate_url")
    return {"schema": "forest-fair-ok-batch/v3", "group_id": GROUP, "scope": list(SCOPE),
            "unchanged_ruby": {"sku": first.SKU, "remote_id": RUBY_ID, "approval_hash": RUBY_HASH},
            "catalog_ids": CATALOGS, "unavailable_skus": sorted(STOCK_HOLD), "excluded_skus": sorted(r["sku"] for r in excluded if r["action"] == "skip_policy"),
            "combined_skus": {r["sku"]: market.COMBINED_SKUS[r["sku"]] for r in excluded if r["action"] == "skip_combined"}, "cards": cards}


def approved_current(root, approved_hash, approval_file=APPROVAL_FILE):
    if not isinstance(approved_hash, str) or not re.fullmatch(r"[a-f0-9]{64}", approved_hash):
        raise pub.OKError("batch_approval_required")
    stored = json.loads(Path(approval_file).read_text(encoding="utf-8"), object_pairs_hook=market.unique_json_pairs)
    manifest = stored.get("manifest")
    if (stored.get("approval_hash") != approved_hash or pub.digest(manifest) != approved_hash
            or not isinstance(manifest, dict) or manifest.get("scope") != list(SCOPE)):
        raise pub.OKError("batch_approval_changed")
    for entry in manifest["cards"]:
        if pub.digest(entry["card"]) != entry["card_hash"]:
            raise pub.OKError("batch_card_hash_changed")
    if make_manifest(root) != manifest:
        raise pub.OKError("batch_source_changed")
    return manifest


def photo_bytes(root, card):
    p = card["product"]["photos"][0]
    raw = (Path(root) / p["relative"]).read_bytes()
    if hashlib.sha256(raw).hexdigest() != p["sha256"] or pub.photo_mime(raw)[0] != card["photo_mime"]:
        raise pub.OKError("batch_photo_changed")
    return raw


def render_html(root, manifest, approval_hash):
    esc = html.escape
    articles = []
    for i, entry in enumerate(manifest["cards"], 1):
        card = entry["card"]; p = card["product"]
        img = base64.b64encode(photo_bytes(root, card)).decode("ascii")
        desc = "".join("<p>"+esc(part).replace("\n","<br>")+"</p>" for part in p["description"].split("\n\n"))
        price = format(p["price"], ",").replace(",", " ")
        articles.append(f'''<article class="card"><div class="visual"><img src="data:{card["photo_mime"]};base64,{img}" alt="{esc(p["title"])}"><span>{i:02d} / 06</span></div>
<div class="body"><div class="category">{esc(card["catalog_name"])} · SKU {esc(card["sku"])}</div><h2>{esc(p["title"])}</h2>
<div class="price">{price} ₽ <small>/ {market.display_weight(card["weight_g"])}</small></div><div class="stock">В наличии по данным каталога</div>
<div class="description">{desc}</div><a class="button" href="{esc(p["url"],quote=True)}" rel="noopener noreferrer">Открыть товар на сайте</a>
<div class="url">{esc(p["url"])}</div>
<details><summary>Параметры согласования</summary>Каталог: {card["catalog_id"]} · 30 дней<br>SHA-256 карточки:<div class="hash">{entry["card_hash"]}</div></details>
</div></article>''')
    return f'''<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:; style-src 'unsafe-inline';">
<title>Forest Fair | Согласование шести карточек ОК</title>
<style>
*{{box-sizing:border-box}} body{{margin:0;background:#e8e9de;color:#27372b;font:16px/1.58 "Segoe UI",Arial,sans-serif}} header{{background:#243d31;color:#f5f2e7;padding:24px max(5vw,24px);display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap}} .brand{{font:27px Georgia,serif;letter-spacing:1px}} .tag{{font-size:12px;letter-spacing:1.5px;text-transform:uppercase;color:#c7d0bc}} main{{max-width:1200px;margin:32px auto;padding:0 20px}} h1{{font:36px Georgia,serif;margin:0 0 8px}} .intro{{margin:0 0 24px;color:#51614e}} .meta{{border:1px solid #d5dacd;border-radius:12px;background:#f8f6ed;padding:18px;margin:0 0 24px}} .hash{{font:12px/1.5 Consolas,monospace;overflow-wrap:anywhere;user-select:all}} .grid{{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:22px}} .card{{background:#fcfbf5;border:1px solid #cbd1c4;border-radius:18px;overflow:hidden;box-shadow:0 14px 40px #253b2d14;display:flex;flex-direction:column}} .visual{{position:relative;background:#d7decd;padding:16px;display:grid;place-items:center}} .visual img{{width:100%;aspect-ratio:1;object-fit:contain;max-height:430px;border-radius:10px}} .visual span{{position:absolute;top:24px;left:25px;padding:4px 10px;background:#243d31;color:#fff;border-radius:20px;font-size:12px}} .body{{padding:25px;flex:1}} .category{{font-size:12px;color:#677958;letter-spacing:.5px}} h2{{font:31px Georgia,serif;margin:8px 0 10px}} .price{{font-size:30px;font-weight:650}} .price small{{font-size:15px;font-weight:400}} .stock{{display:inline-block;background:#e2ead7;color:#3e6341;border-radius:20px;font-size:12px;padding:4px 10px;margin:6px 0 15px}} .description p{{margin:0 0 12px}} .button{{background:#355d44;color:white;display:inline-block;padding:11px 18px;border-radius:9px;text-decoration:none}} .url{{font-size:12px;overflow-wrap:anywhere;color:#53634d;margin-top:8px}} details{{margin-top:16px;color:#51614e;font-size:13px}} @media(max-width:780px){{.grid{{grid-template-columns:1fr}}}}
</style></head><body><header><span class="brand">FOREST FAIR <span class="tag">· Лесная ярмарка</span></span><span class="tag">Одноклассники · предпросмотр</span></header>
<main><h1>Шесть карточек для согласования</h1><p class="intro">4 китайских чая, мицелий ежовика (розница и опт в одной карточке) и таёжный сбор. Не опубликовано. Лисички обоих сортов отсутствуют и исключены. ГАБА Рубиновая подготовлена отдельным обновлением, не входит в этот пакет. Состав и назначение, не указанные на сайте, не придуманы; остальные исключённые позиции не включены.</p>
<div class="meta"><strong>Одобрение всего пакета: SHA-256</strong><div class="hash">{approval_hash}</div>Группа {GROUP} · Каждая карточка имеет отдельный хеш. Публикация возможна только по отдельному согласованию.</div>
<div class="grid">{"".join(articles)}</div></main></body></html>'''



RUBY_UPDATE_FILE = BASE / "OK_RUBY_UPDATE_APPROVAL.json"
RUBY_PREVIEW_FILE = BASE / "OK_RUBY_UPDATE_PREVIEW.html"

def ruby_update_manifest(root, remote):
    old = first.make_manifest(root, ruby_legacy=True)
    if pub.digest(old) != RUBY_HASH or not matches_card(remote, old):
        raise pub.OKError("ruby_update_remote_changed")
    photo_ids = remote.get("photo_ids")
    if (not isinstance(photo_ids,list) or len(photo_ids)!=1
            or not isinstance(photo_ids[0],str) or not photo_ids[0].isdecimal()):
        raise pub.OKError("ruby_existing_photo_unverified")
    card = dict(old)
    p = dict(old["product"])
    p["title"] += " (" + market.display_weight(old["weight_g"]) + ")"
    text = p["description"]
    start=text.index("🍃 Как заваривать")
    packs=text.index("📦 Доступная фасовка")
    delivery=text.index("🚚 Доставка")
    p["description"] = text[:start]+text[packs:delivery]+text[start:packs]+text[delivery:]
    card["product"] = p
    card["schema"] = "forest-fair-ok-ruby-edit/v1"
    card["remote_id"] = RUBY_ID
    card["old_approval_hash"] = RUBY_HASH
    card["existing_photo_id"] = photo_ids[0]
    card["attachment"] = {"media":[{"type":"text","text":p["title"]},
        {"type":"text","text":p["description"]},
        {"type":"photo","list":[{"existing_photo_id":photo_ids[0],"group":True}]},
        {"type":"product","price":p["price"],"lifetime":p["lifetime"],"partner_link":p["url"]}]}
    return card

def render_ruby_update(root, card, h):
    # Reuse first-card local preview with the new confirmed-content hash.
    raw=(Path(root)/card["product"]["photos"][0]["relative"]).read_bytes()
    text=first.render_html(card,h,raw)
    return text.replace("Локальный предварительный просмотр. Не опубликовано.", "Предпросмотр отдельного обновления существующей карточки. Изменения не отправлены.")

def matches_card(remote, card):
    p = card["product"]
    return (remote.get("owner_ref") == "group:" + GROUP and remote.get("status") == "ACTIVE"
            and not remote.get("moderation") and set(remote.get("catalogs", [])) == {card["catalog_id"]}
            and remote.get("url") == p["url"] and market.price_equal(p["price"], remote.get("price"))
            and remote.get("text") == [p["title"], p["description"]]
            and remote.get("photo_count") == len(p["photos"]) and remote.get("lifetime") == 30
            and remote.get("product_title") in (None, p["title"]) and remote.get("currency") in (None, "RUB"))


async def checked_plan(client, ledger, root, manifest, completed=()):
    if client.settings.group != GROUP:
        raise pub.OKError("batch_wrong_group")
    desired, excluded = market.load_desired(root)
    known = ledger.products(GROUP)
    completed = set(completed)
    if not completed.issubset(SCOPE) or set(known) != {first.SKU} | completed:
        raise pub.OKError("batch_existing_ledger_requires_review")
    if known[first.SKU]["remote_id"] != RUBY_ID or market.pending_skus(ledger, GROUP, desired):
        raise pub.OKError("batch_pending_or_wrong_ruby")
    catalogs, remote = await market.snapshot(client, known)
    ids = {v["remote_id"] for v in known.values()}
    if catalogs != CATALOGS or set(remote) != ids or len(ids) != len(known):
        raise pub.OKError("batch_inventory_changed")
    ruby = first.make_manifest(root, ruby_legacy=True)
    if pub.digest(ruby) != RUBY_HASH:
        raise pub.OKError("batch_ruby_changed")
    if not matches_card(remote[RUBY_ID], ruby) or known[first.SKU]["fingerprint"] != pub.digest(ruby["product"]):
        raise pub.OKError("batch_ruby_changed")
    cards = {entry["card"]["sku"]: entry["card"] for entry in manifest["cards"]}
    for sku in completed:
        record = known[sku]
        if record["fingerprint"] != pub.digest(cards[sku]["product"]) or not matches_card(remote[record["remote_id"]], cards[sku]):
            raise pub.OKError("batch_readback_mismatch")
    remain = [sku for sku in SCOPE if sku not in completed]
    if not remain:
        return None
    plan = market.build_plan(GROUP, desired, excluded, catalogs, remote, known, online=True, pending=(), scope=remain)
    rows = {r["sku"]:r for r in plan["rows"]}
    if set(rows) != set(remain):
        raise pub.OKError("batch_plan_scope_changed")
    for sku in remain:
        row, card = rows[sku], cards[sku]
        if (row["action"] != "create" or row["remote_id"] is not None or row["catalog_id"] != card["catalog_id"]
                or row["product"] != card["product"] or row["previous"] is not None):
            raise pub.OKError("batch_create_conflict")
    return plan


class CardGuard:
    """One exact card only, no edit/close/post, no repeated photo or add."""
    def __init__(self, client, root, manifest, approval_hash, card, approval_file):
        self.client, self.settings, self.allow_write = client, client.settings, client.allow_write
        self.root, self.manifest, self.approval_hash = Path(root), manifest, approval_hash
        self.card, self.approval_file = card, approval_file
        self.photo_attempted = self.add_dispatched = False
        self.token = None

    def check(self):
        if not self.allow_write or self.settings.mode != "live" or self.settings.group != GROUP:
            raise pub.OKError("batch_write_disabled")
        if approved_current(self.root, self.approval_hash, self.approval_file) != self.manifest:
            raise pub.OKError("batch_source_changed")

    async def photo(self, path, *, expected_hash):
        self.check()
        verified = self.card["product"]["photos"][0]
        if self.photo_attempted or Path(path).resolve() != (self.root / verified["relative"]).resolve() or expected_hash != verified["sha256"]:
            raise pub.OKError("batch_wrong_photo")
        self.photo_attempted = True
        self.token = await self.client.photo(path, expected_hash=expected_hash)
        return self.token

    async def call(self, method, **params):
        if self.settings.group != GROUP or ("gid" in params and params["gid"] != GROUP):
            raise pub.OKError("batch_wrong_group")
        if method in first.READ:
            return await self.client.call(method, **params)
        if method != "market.add" or self.add_dispatched:
            raise pub.OKError("batch_write_forbidden")
        self.check()
        if (not self.token or set(params) != {"gid","type","catalog_ids","attachment"}
                or params["gid"] != GROUP or params["type"] != "GROUP_PRODUCT"
                or params["catalog_ids"] != self.card["catalog_id"]
                or json.loads(params["attachment"]) != first.attachment_for(self.card["product"], self.token)):
            raise pub.OKError("batch_unapproved_payload")
        self.add_dispatched = True
        return await self.client.call(method, **params)


async def publish_approved(client, ledger, root, approved_hash, approval_file=APPROVAL_FILE):
    """Future explicit approval only. Stop on first failure; never resume automatically."""
    manifest = approved_current(root, approved_hash, approval_file)
    completed = []
    await checked_plan(client, ledger, root, manifest)
    for entry in manifest["cards"]:
        card = entry["card"]; sku = card["sku"]
        if approved_current(root, approved_hash, approval_file) != manifest:
            raise pub.OKError("batch_source_changed")
        plan = await checked_plan(client, ledger, root, manifest, completed)
        row = next(r for r in plan["rows"] if r["sku"] == sku)
        scoped = dict(plan, scope=[sku], rows=[row])
        guard = CardGuard(client, root, manifest, approved_hash, card, approval_file)
        result = await market.apply_plan(guard, ledger, root, scoped, pub.digest(scoped))
        if result != [(sku,"create")] or not guard.add_dispatched:
            raise pub.OKError("batch_not_created")
        completed.append(sku)
        await checked_plan(client, ledger, root, manifest, completed)
    return completed


async def run(args):
    # Local vault, no manually repeated keys; only the explicit future publish
    # switch enables write calls, and no retry is attempted on exceptions.
    from local_secret_store import load_ok_profile
    values = load_ok_profile()
    live = args.publish_approved is not None
    if live and not args.confirm_one_batch:
        raise pub.OKError("batch_separate_confirmation_required")
    s = pub.Settings({"OK_PUBLISHER_MODE":"live" if live else "dry-run","OK_PUBLISHER_GROUP_ID":GROUP,
                      "OK_PUBLISHER_APPLICATION_KEY":values["application_key"],
                      "OK_PUBLISHER_ACCESS_TOKEN":values["access_token"],
                      "OK_PUBLISHER_APPLICATION_SECRET":values["application_secret_key"],
                      "OK_PUBLISHER_DB":str(ROOT/"ok_publisher.sqlite3")})
    ledger=pub.Ledger(s.db)
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25,connect=8),trust_env=False) as session:
        client=pub.Client(session,s,allow_write=live)
        if live:
            completed=await publish_approved(client,ledger,ROOT,args.publish_approved)
            print(json.dumps({"completed":completed},ensure_ascii=False))
            return
        manifest=make_manifest(ROOT) if args.prepare else approved_current(ROOT,args.check_approved)
        approval_hash=pub.digest(manifest)
        plan=await checked_plan(client,ledger,ROOT,manifest)
        if args.prepare:
            APPROVAL_FILE.write_text(json.dumps({"approval_hash":approval_hash,"manifest":manifest},ensure_ascii=False,indent=2),encoding="utf-8")
            known = ledger.products(GROUP)
            _, remote = await market.snapshot(client, known)
            ruby = ruby_update_manifest(ROOT, remote[RUBY_ID])
            rh = pub.digest(ruby)
            RUBY_UPDATE_FILE.write_text(json.dumps({"approval_hash":rh,"manifest":ruby},ensure_ascii=False,indent=2),encoding="utf-8")
            RUBY_PREVIEW_FILE.write_text(render_ruby_update(ROOT,ruby,rh),encoding="utf-8")
            preview = render_html(ROOT,manifest,approval_hash)
            link = '<div class="meta"><strong>Отдельное изменение ГАБА Рубиновой (50 г)</strong><p>Существующий ID '+RUBY_ID+'; фото сохраняется. <a href="OK_RUBY_UPDATE_PREVIEW.html">Посмотреть проект изменения</a></p><div class="hash">'+rh+'</div></div>'
            PREVIEW_FILE.write_text(preview.replace("</main>",link+"</main>"),encoding="utf-8")
            DRY_RUN_FILE.write_text(json.dumps({"read_only":True,"approval_hash":approval_hash,"plan_hash":pub.digest(plan),
                "checked_at":datetime.now().astimezone().isoformat(),"credential_source":"dpapi_current_user",
                "existing_ruby_id":RUBY_ID,"existing_ruby_unchanged":True,
                "rows":[{k:r[k] for k in ("sku","action","catalog_id","remote_id")} for r in plan["rows"]]},ensure_ascii=False,indent=2),encoding="utf-8")
        print(json.dumps({"approval_hash":approval_hash,"cards":[{"sku":c["card"]["sku"],"card_hash":c["card_hash"],
            "price":c["card"]["product"]["price"],"weight_g":c["card"]["weight_g"],"pack_options":c["card"]["pack_options"]}
            for c in manifest["cards"]],"create_count":len(plan["rows"]),"excluded_count":len(manifest["excluded_skus"]),"read_only":True},ensure_ascii=False))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    action=parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--prepare",action="store_true",help="Read-only preview; never submits photos/cards")
    action.add_argument("--check-approved",metavar="SHA256",help="Read-only verify hashes and inventory")
    action.add_argument("--publish-approved",metavar="SHA256",help="Future owner-authorized single batch")
    parser.add_argument("--confirm-one-batch",action="store_true",help="Required separately for write mode")
    args=parser.parse_args()
    try:
        asyncio.run(run(args))
    except pub.OKError as exc:
        print(json.dumps({"status":"stopped_no_automatic_retry","reason":exc.kind,"code":exc.code}))
        raise SystemExit(2) from None
    except Exception as exc:
        print(json.dumps({"status":"stopped_no_automatic_retry","reason":type(exc).__name__}))
        raise SystemExit(2) from None


if __name__=="__main__":
    main()
