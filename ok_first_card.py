"""Local-only first card preparation. No network unless future explicit approved GUI action."""
import argparse
import asyncio
import base64
import hashlib
import html
import json
import queue
import re
import threading
from datetime import datetime
from pathlib import Path
import aiohttp

import ok_market as market
import ok_publisher as pub

ROOT = pub.ROOT
BASE = ROOT.parent
SKU = "gaba_tea"
GROUP = "70000062509587"
CATALOG = "159274639854355"
PHOTOPATH = "Pictures/gaba_tea.jpg"
PAGE = "products/gaba-rubinovaya/index.html"
MANIFEST = BASE / "GABA_RUBY_APPROVAL.json"
PREVIEW = BASE / "GABA_RUBY_PREVIEW.html"
READ = frozenset({"market.getCatalogsByGroup", "market.getProducts", "market.getByCatalog", "market.getByIds"})


def bytes_hash(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def make_manifest(root, *, ruby_legacy=False):
    root = Path(root).resolve()
    desired, _ = market.load_desired(root, ruby_legacy=ruby_legacy)
    order = json.loads((root / "order_catalog.json").read_text(encoding="utf-8"), object_pairs_hook=market.unique_json_pairs)
    p = desired[SKU]
    entry = order[SKU]
    options = market.ruby_pack_options(root, entry)
    title = "ГАБА Рубиновая" if ruby_legacy else "ГАБА Рубиновая (" + market.display_weight(entry["baseGrams"]) + ")"
    if (p["title"] != title or p["description"] != market.ruby_description(root, entry, legacy=ruby_legacy)
            or p["url"] != market.RUBY_URL or p["category"] != "tea" or not p["available"]
            or p["lifetime"] != 30 or entry["baseGrams"] != entry["minGrams"]
            or len(p["photos"]) != 1 or p["photos"][0]["relative"] != PHOTOPATH):
        raise pub.OKError("canary_source_differs")
    # Verify storefront JSON-LD price, link, inventory and unit against order source.
    parser = market.ProductPage()
    parser.feed((root / PAGE).read_text(encoding="utf-8"))
    data = json.loads("".join(parser.ld), object_pairs_hook=market.unique_json_pairs)
    if not isinstance(data, list):
        data = [data]
    products = [x for x in data if isinstance(x, dict) and x.get("@type") == "Product" and x.get("sku") == SKU]
    if len(products) != 1:
        raise pub.OKError("canary_source_differs")
    offer = products[0]["offers"]
    spec = offer["priceSpecification"]
    if (not market.price_equal(offer["price"], p["price"]) or not market.price_equal(spec["price"], p["price"])
            or offer["priceCurrency"] != "RUB" or spec["priceCurrency"] != "RUB"
            or spec["referenceQuantity"] != {"@type":"QuantitativeValue","value":entry["baseGrams"],"unitCode":"GRM"}
            or offer["availability"] != "https://schema.org/InStock"
            or offer["url"] != p["url"]):
        raise pub.OKError("canary_storefront_mismatch")
    return {"schema": "forest-fair-ok-first-card/v2", "sku": SKU, "group_id": GROUP,
            "catalog_id": CATALOG, "catalog_name": "Китайские чаи", "product": p,
            "weight_g": entry["baseGrams"], "pack_options": options, "currency": "RUB", "api_type": "GROUP_PRODUCT",
            "source_order_entry_hash": pub.digest(entry), "source_page_sha256": bytes_hash(root / PAGE)}


def approved_current(root, approved_hash, manifest_file=MANIFEST):
    if not isinstance(approved_hash, str) or re.fullmatch(r"[a-f0-9]{64}", approved_hash) is None:
        raise pub.OKError("approval_required")
    stored = json.loads(Path(manifest_file).read_text(encoding="utf-8"))
    current = make_manifest(root)
    if (stored.get("approval_hash") != approved_hash or pub.digest(stored.get("manifest")) != approved_hash
            or pub.digest(current) != approved_hash):
        raise pub.OKError("approved_card_changed")
    return current


def attachment_for(product, photo_token):
    return {"media": [
        {"type":"text","text":product["title"]},
        {"type":"text","text":product["description"]},
        {"type":"photo","list":[{"id":photo_token}]},
        {"type":"product","price":product["price"],"lifetime":product["lifetime"],"partner_link":product["url"]},
    ]}


def render_html(manifest, approval_hash, photo_bytes):
    p=manifest["product"]
    esc=html.escape
    img=base64.b64encode(photo_bytes).decode("ascii")
    desc="".join("<p>"+esc(x).replace("\n","<br>")+"</p>" for x in p["description"].split("\n\n"))
    price=f"{p['price']:,}".replace(","," ")
    return f"""<!doctype html>
<html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:; style-src 'unsafe-inline';">
<title>Forest Fair | Предпросмотр ГАБА Рубиновой</title>
<style>
:root{{color-scheme:light;--green:#253b2d;--muted:#758071;--paper:#f9f6ec;--line:#deded2}}
*{{box-sizing:border-box}} body{{margin:0;background:#e8e9de;color:#27372b;font:16px/1.6 "Segoe UI",Arial,sans-serif}}
header{{background:#243d31;color:#f5f2e7;padding:22px max(5vw,24px);display:flex;align-items:center;justify-content:space-between;gap:12px}}
.brand{{font-family:Georgia,serif;font-size:25px;letter-spacing:1px}} .tag{{font-size:12px;text-transform:uppercase;letter-spacing:2px;color:#c7d0bc}}
main{{max-width:1120px;margin:36px auto;padding:0 20px}} .notice{{font-size:13px;color:#51614e;margin:0 0 15px;letter-spacing:.4px}}
.card{{display:grid;grid-template-columns: minmax(0,1fr) minmax(0,1.05fr);background:var(--paper);border:1px solid var(--line);box-shadow:0 16px 55px #253b2d15;border-radius:20px;overflow:hidden}}
.photo{{padding:22px;background:#d7decd;display:flex;align-items:center;justify-content:center}} .photo img{{width:100%;height:auto;max-height:620px;object-fit:contain;display:block;border-radius:12px}}
.content{{padding:36px}} .eyebrow{{font-size:12px;text-transform:uppercase;letter-spacing:2px;color:#677958}}
h1{{font:normal clamp(30px,4vw,47px)/1.15 Georgia,serif;margin:12px 0 18px;letter-spacing:-.7px}}
.price{{font-size:32px;font-weight:650;color:#243d31;letter-spacing:-1px}} .unit{{font-size:15px;font-weight:400;color:#647460;letter-spacing:0}}
.stock{{display:inline-block;margin:8px 0 10px;padding:4px 12px;border-radius:30px;background:#e2ead7;font-size:13px;color:#3e6341}}
.description p{{margin:0 0 13px}} .description{{margin:10px 0 24px}}
a.button{{background:#355d44;color:white;padding:13px 22px;display:inline-block;border-radius:10px;text-decoration:none;font-weight:600}}
.url{{font-size:12px;overflow-wrap:anywhere;color:#53634d;margin-top:8px}}
.meta{{margin-top:20px;background:#f1f0e5;border:1px solid #d5dacd;border-radius:12px;padding:20px;font-size:13px}}
.meta strong{{display:block;margin-bottom:8px}} .hash{{font:12px/1.5 Consolas,monospace;overflow-wrap:anywhere}}
@media(max-width:720px){{header{{flex-wrap:wrap}}main{{margin:20px auto}}.card{{grid-template-columns:1fr}}.photo{{padding:14px}}.content{{padding:24px}}}}
</style></head><body>
<header><div class="brand">FOREST FAIR <span class="tag">· Лесная ярмарка</span></div><div class="tag">Предпросмотр товара ОК</div></header>
<main><p class="notice">Локальный предварительный просмотр. Не опубликовано. Подлинная фотография из каталога сайта.</p>
<article class="card"><div class="photo"><img alt="{esc(p['title'])}" src="data:image/jpeg;base64,{img}"></div>
<div class="content"><div class="eyebrow">{esc(manifest['catalog_name'])} · Томск</div>
<h1>{esc(p['title'])}</h1><div class="price">{price} ₽ <span class="unit">/ {manifest['weight_g']} г</span></div>
<span class="stock">В наличии</span><div class="description">{desc}</div>
<a class="button" href="{esc(p['url'],quote=True)}" rel="noopener noreferrer">Открыть товар на сайте</a>
<div class="url">{esc(p['url'])}</div></div></article>
<section class="meta"><strong>Параметры будущего объявления</strong>
Группа: {GROUP} · Каталог: {CATALOG} · SKU: {SKU} · Запрашиваемый срок: {p['lifetime']} дней<br>
Формат API: заголовок → описание → одна фотография → сведения о товаре.<br>
Хеш подтверждаемого содержимого: <span class="hash">{approval_hash}</span><br>
Это эскиз содержания, а не точная копия интерфейса Одноклассников.
</section></main></body></html>"""


def prepare(root=ROOT, manifest_file=MANIFEST, preview_file=PREVIEW):
    manifest=make_manifest(root)
    approval=pub.digest(manifest)
    photo=(Path(root)/PHOTOPATH).read_bytes()
    if hashlib.sha256(photo).hexdigest()!=manifest["product"]["photos"][0]["sha256"] or photo[:2]!=b"\xff\xd8":
        raise pub.OKError("photo_changed")
    Path(manifest_file).write_text(json.dumps({"approval_hash":approval,"manifest":manifest},ensure_ascii=False,indent=2),encoding="utf-8")
    Path(preview_file).write_text(render_html(manifest,approval,photo),encoding="utf-8")
    return approval


class FirstCardClient:
    """Independent guard: only read methods and ONE exact add/approved photo.
    A valid manifest hash is required again immediately before dispatch.
    """
    def __init__(self, client, root, manifest, approved_hash, manifest_file):
        self.client=client
        self.settings=client.settings
        self.allow_write=client.allow_write
        self.root=Path(root).resolve()
        self.manifest=manifest
        self.hash=approved_hash
        self.manifest_file=manifest_file
        self.photo_attempted=False
        self.card_dispatched=False
        self.token=None

    def check_context(self):
        if not self.allow_write or self.settings.mode!="live" or self.settings.group!=GROUP:
            raise pub.OKError("canary_wrong_group_or_mode")
        if approved_current(self.root,self.hash,self.manifest_file)!=self.manifest:
            raise pub.OKError("approved_card_changed")

    async def photo(self,path,*,expected_hash):
        self.check_context()
        expected=self.manifest["product"]["photos"][0]
        if (self.photo_attempted or Path(path).resolve()!=(self.root/PHOTOPATH).resolve()
                or expected_hash!=expected["sha256"]):
            raise pub.OKError("canary_photo_not_approved")
        self.photo_attempted=True
        self.token=await self.client.photo(path,expected_hash=expected_hash)
        return self.token

    async def call(self,method,**params):
        if method in READ:
            if self.settings.group!=GROUP or ("gid" in params and params["gid"]!=GROUP):
                raise pub.OKError("canary_wrong_group")
            return await self.client.call(method,**params)
        if method!="market.add" or self.card_dispatched:
            raise pub.OKError("canary_write_forbidden")
        self.check_context()
        if (not self.token or set(params)!={"gid","type","catalog_ids","attachment"}
                or params["gid"]!=GROUP or params["type"]!="GROUP_PRODUCT" or params["catalog_ids"]!=CATALOG
                or json.loads(params["attachment"])!=attachment_for(self.manifest["product"],self.token)):
            raise pub.OKError("canary_payload_not_approved")
        self.card_dispatched=True
        return await self.client.call(method,**params)


async def verify_created(client,ledger,product,rid):
    known=ledger.products(GROUP)
    catalogs,remote=await market.snapshot(client,known)
    card=remote.get(rid)
    if (catalogs.get("tea")!=CATALOG or not card or card.get("owner_ref")!="group:"+GROUP
            or CATALOG not in card["catalogs"] or card["status"]!="ACTIVE" or card.get("moderation")
            or card.get("url")!=product["url"] or not market.price_equal(product["price"],card.get("price"))
            or card.get("text")!=[product["title"],product["description"]]
            or card.get("photo_count")!=1 or card.get("lifetime")!=30
            or card.get("currency") not in (None,"RUB")
            or card.get("product_title") not in (None,product["title"])
            or sum(market.product_identity(v.get("url"))==market.product_identity(product["url"]) for v in remote.values())!=1):
        raise pub.OKError("canary_readback_mismatch")
    return {"status":"created_and_verified","product_id":rid,"group_id":GROUP,"catalog_id":CATALOG,
            "verified":["owner","catalog","status","text","price","url","photo_count","lifetime","unique_url"],
            "timing":card.get("timing"),"server_confirmed_expires_at":None}


async def publish_one(client, ledger, root, approved_hash, manifest_file=MANIFEST):
    manifest=approved_current(root,approved_hash,manifest_file)
    guard=FirstCardClient(client,root,manifest,approved_hash,manifest_file)
    guard.check_context()
    known=ledger.products(GROUP)
    desired,excluded=market.load_desired(root)
    if SKU in known or SKU in market.pending_skus(ledger,GROUP,desired):
        raise pub.OKError("canary_already_known_or_pending")
    catalogs,remote=await market.snapshot(guard,known)
    if catalogs.get("tea")!=CATALOG:
        raise pub.OKError("canary_catalog_mismatch")
    plan=market.build_plan(GROUP,desired,excluded,catalogs,remote,known,online=True,
                           pending=market.pending_skus(ledger,GROUP,desired),scope=[SKU])
    rows=plan["rows"]
    if (len(rows)!=1 or rows[0]["sku"]!=SKU or rows[0]["action"]!="create" or rows[0]["catalog_id"]!=CATALOG
            or rows[0]["product"]!=manifest["product"] or rows[0]["remote_id"] is not None):
        raise pub.OKError("canary_not_unique_create")
    # Reuse audited transaction, pending ledger and after-photo recheck.
    result=await market.apply_plan(guard,ledger,root,plan,pub.digest(plan))
    if result!=[(SKU,"create")] or not guard.card_dispatched:
        raise pub.OKError("canary_not_created")
    record=ledger.products(GROUP).get(SKU)
    if not record:
        raise pub.OKError("canary_missing_record")
    rid=record["remote_id"]
    try:
        return await verify_created(guard,ledger,manifest["product"],rid)
    except Exception as exc:
        # A confirmed add will never be retried just because read-back failed.
        return {"status":"create_acknowledged_readback_unverified","product_id":rid,
                "reason":exc.kind if isinstance(exc,pub.OKError) else type(exc).__name__}


async def run_future_approved(app,token,secret,approved_hash):
    settings=pub.Settings({"OK_PUBLISHER_MODE":"live","OK_PUBLISHER_GROUP_ID":GROUP,
                           "OK_PUBLISHER_APPLICATION_KEY":app,"OK_PUBLISHER_ACCESS_TOKEN":token,
                           "OK_PUBLISHER_APPLICATION_SECRET":secret,
                           "OK_PUBLISHER_DB":str(ROOT/"ok_publisher.sqlite3")})
    ledger=pub.Ledger(settings.db)
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25,connect=8),trust_env=False) as session:
        try:
            return await publish_one(pub.Client(session,settings,allow_write=True),ledger,ROOT,approved_hash)
        except Exception as exc:
            # No exception text or raw payloads (may contain URLs or secrets).
            return {"status":"stopped_no_automatic_retry","reason":exc.kind if isinstance(exc,pub.OKError) else type(exc).__name__,
                    "code":exc.code if isinstance(exc,pub.OKError) else None,
                    "pending_requires_reconciliation":SKU in market.pending_skus(ledger,GROUP,{SKU})}


def launch_future_gui(approved_hash):
    """Only invoked after separate explicit approval; vault never grants write authority."""
    from local_secret_store import ok_store, validate_ok, load_ok_profile
    manifest=approved_current(ROOT,approved_hash)
    import tkinter as tk
    from tkinter import ttk,messagebox
    root=tk.Tk()
    root.title("Forest Fair — согласованная одна карточка")
    root.geometry("890x380")
    panel=ttk.Frame(root,padding=16);panel.pack(fill="both",expand=True)
    panel.columnconfigure(1,weight=1)
    p=manifest["product"]
    ttk.Label(panel,text=f"{p['title']} · {p['price']} ₽ / {manifest['weight_g']} г",font=("Segoe UI",14,"bold")).grid(row=0,columnspan=3,sticky="w")
    ttk.Label(panel,text=f"Группа {GROUP}; каталог {CATALOG}; SKU {SKU}\nХеш: {approved_hash}\nБудет предпринята только одна согласованная попытка создания. Секреты получены локально из DPAPI при подтверждении; хранение не даёт разрешения на запись.",wraplength=820).grid(row=1,columnspan=3,sticky="w",pady=10)
    confirm=tk.BooleanVar(value=False)
    ttk.Checkbutton(panel,variable=confirm,text="Я проверил HTML и подтверждаю создание именно этой одной карточки").grid(row=3,columnspan=3,sticky="w",pady=12)
    status=tk.StringVar()
    ttk.Label(panel,textvariable=status,wraplength=820).grid(row=5,columnspan=3,sticky="w",pady=8)
    messages=queue.Queue()
    def worker():
        try:
            values=load_ok_profile()
            result=asyncio.run(run_future_approved(values["application_key"],values["access_token"],values["application_secret_key"],approved_hash))
            result.update(checked_at=datetime.now().astimezone().isoformat(),approval_hash=approved_hash,sku=SKU,group_id=GROUP,catalog_id=CATALOG,credential_source="dpapi_current_user")
            name="gaba_ruby_publish_result_"+datetime.now().strftime("%Y%m%d_%H%M%S_%f")+".json"
            (BASE/name).write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding="utf-8")
            messages.put(name)
        except Exception:
            messages.put(None)
    def submit():
        if not confirm.get():
            messagebox.showwarning("Подтверждение","Сначала проверьте предпросмотр и подтвердите одну карточку.");return
        if ok_store().status(validator=validate_ok)!="stored":
            messagebox.showwarning("Профиль","Откройте менеджер секретов OK Publisher. Публикация не выполняется.");return
        start.configure(state="disabled")
        status.set("Проверка и одна попытка. Не закрывайте окно до результата.")
        threading.Thread(target=worker,daemon=True).start();root.after(100,poll)
    def poll():
        try: name=messages.get_nowait()
        except queue.Empty:root.after(100,poll);return
        status.set(("Отчёт: "+name+". Сообщите Dot «Готово».") if name else "Не удалось получить подтверждение. Не повторяйте. Сообщите Dot.")
    root.report_callback_exception=lambda *_:status.set("Ошибка интерфейса. Не повторяйте.")
    start=ttk.Button(panel,text="Создать одну согласованную карточку",command=submit);start.grid(row=4,column=0,sticky="w")
    ttk.Button(panel,text="Закрыть",command=root.destroy).grid(row=4,column=1,sticky="e")
    stored=ok_store().status(validator=validate_ok)
    status.set("Профиль OK_Publisher сохранён; ожидается подтверждение." if stored=="stored" else "Сохранённый профиль недоступен. Используйте менеджер секретов.")
    if stored!="stored":start.configure(state="disabled")
    root.mainloop()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    action=parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--prepare",action="store_true",help="Offline only; never reads secrets or contacts API")
    action.add_argument("--publish-approved",metavar="SHA256",help="Future separate approved publication; manual GUI")
    args=parser.parse_args()
    if args.prepare:
        print("APPROVAL_HASH",prepare())
        print("PREVIEW",PREVIEW)
    else:
        launch_future_gui(args.publish_approved)


if __name__=="__main__":
    main()
