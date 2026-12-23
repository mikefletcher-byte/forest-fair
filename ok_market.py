"""Catalog synchronization using checkout order_catalog.json + existing Product JSON-LD.
Default: offline preview. Online preview reads only. Apply needs live mode and exact plan hash.
"""
import argparse
import asyncio
import hashlib
import json
import re
import time
from contextlib import closing
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit, unquote

import aiohttp

from ok_publisher import Client, Ledger, OKError, ROOT, Settings, compact, digest, MAX_PHOTO

# Explicit scope: ordinary tea, chanterelles, exact confirmed non-medical mycelium and herb listings.
# Lion wholesale is a combined offer, never a separate card. Other categories remain excluded.
CATALOG_NAMES = {"tea": "Китайские чаи", "mushrooms": "Грибы и мицелий", "herbs": "Таёжные сборы"}
ALLOWED = {
    "gaba_tea": "tea", "gaba_topaz": "tea", "gaba_diamond": "tea",
    "puer_tea": "tea", "puer_xiatuo": "tea",
    "chanterelle_1": "mushrooms", "chanterelle_2": "mushrooms",
    "lion_mane_1kg": "mushrooms", "taiga_herbs": "herbs",
}
REVIEW_ONLY = {"lion_mane": "mushrooms"}
COMBINED_SKUS = {"lion_mane": "lion_mane_1kg"}
OWNER_STOCK_HOLD = frozenset({"chanterelle_1", "chanterelle_2"})  # 2026-12-23: owner confirmed no stock
LIFETIME = 30
RUBY_URL = "https://forest-fair.ru/products/gaba-rubinovaya/"
RUBY_DESCRIPTION_TEMPLATE = 'ГАБА Рубиновая (GABA Ruby)\n\nБархатный чай с выразительными ягодными нотами и мягким медовым оттенком. Отличный выбор для неспешного чаепития.\n\n🍃 Как заваривать\n\nВозьмите 5-7 г чая на чайник и воду температурой 85-90 °C. Заваривайте короткими проливами. Одной закладки может хватить на 6-8 проливов.\n\n📦 Доступная фасовка\n\n{packs}\n\n🚚 Доставка по Томску и всей России.\nСамовывоз в пос. Зональная Станция по предварительному звонку.\n\nВыберите подходящий вес и оформите заказ на нашем сайте.\n\n🌿 Forest Fair | Лесная ярмарка'
RUBY_SOURCE_FACTS = ['Бархатный вкус с нотами ягод и мёда.', 'GABA Ruby', 'Возьмите 5–7 г чая на чайник и воду температурой 85–90 °C.', 'Заваривайте короткими проливами.', 'одной закладки может хватить на 6–8 проливов.', 'пос. Зональная Станция', 'Доставка по Томску и России', 'Согласуйте время по телефону']
RENEW_WINDOW = 3 * 86400
STATUS = {"ACTIVE", "CLOSED", "AUTO_CLOSED", "SOLD", "OUT_OF_STOCK"}
FORBIDDEN = re.compile(r"мухомор|псилоциб|психотроп|наркот|пантерн|микродоз|галлюцин|целеб|лечеб|лечени|исцел|противопаразит|иммунитет", re.I)


class ProductPage(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.ld = []
        self.lead = []
        self.in_ld = self.in_lead = False
    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "script" and attrs.get("type") == "application/ld+json":
            self.in_ld = True
        if tag == "p" and "lead" in attrs.get("class", "").split():
            self.in_lead = True
    def handle_endtag(self, tag):
        if tag == "script":
            self.in_ld = False
        if tag == "p":
            self.in_lead = False
    def handle_data(self, data):
        if self.in_ld:
            self.ld.append(data)
        if self.in_lead:
            self.lead.append(data)


def safe_site_url(value, prefix):
    if not isinstance(value, str):
        raise OKError("invalid_site_url")
    u = urlsplit(value)
    if u.scheme != "https" or u.netloc != "forest-fair.ru" or not u.path.startswith(prefix) or ".." in u.path or u.query or u.fragment:
        raise OKError("invalid_site_url")
    return u.path


def product_identity(value):
    """Conservative comparison key for storefront aliases, not adoption permission."""
    try:
        path = unquote(safe_site_url(value, "/products/"))
    except (OKError, ValueError):
        return None
    if not path.startswith("/products/") or any(part in {".", ".."} for part in path.split("/")):
        return None
    path = re.sub(r"/+", "/", path).rstrip("/")
    if path.endswith("/index.html"):
        path = path[:-len("/index.html")]
    return path if path != "/products" else None


def timing_fields(topic, block):
    """Preserve server observations without assuming STATUS_TTL units or meaning."""
    def scalar_int(value):
        if isinstance(value, list) and len(value) == 1:
            value = value[0]
        if type(value) is int:
            return value
        if isinstance(value, str) and re.fullmatch(r"[0-9]{1,16}", value):
            return int(value)
        return None
    published = scalar_int(topic.get("publication_date_ms"))
    lifetime = scalar_int(block.get("product_lifetime"))
    ttl = scalar_int(topic.get("status_ttl"))
    created = scalar_int(topic.get("created_ms"))
    calculated = (published // 1000 + lifetime * 86400
                  if published is not None and 946684800000 <= published <= 4102444800000 and lifetime == LIFETIME else None)
    return {"publication_date_ms": published, "created_ms": created,
            "product_lifetime": lifetime, "status_ttl_raw": ttl,
            "server_based_estimated_expires_at": calculated,
            "server_confirmed_expires_at": None}


def unique_json_pairs(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise OKError("duplicate_source_json_key")
        out[key] = value
    return out


def ruby_presets(root):
    """Read the actual storefront SKU presets, never execute embedded JS."""
    vals = []
    for name in ("index.htm", "index.html"):
        source = (Path(root) / name).read_text(encoding="utf-8")
        # SKU object has id first and the presets before category in both checkout files.
        matches = re.findall(r'\{\s*id\s*:\s*["\']gaba_tea["\']\s*,(.{0,2000}?)\bcategory\s*:', source, re.S)
        if len(matches) != 1:
            raise OKError("ruby_presets_unverified")
        packs = re.findall(r'\bpresets\s*:\s*(\[[^\]]{1,200}\])', matches[0])
        if len(packs) != 1:
            raise OKError("ruby_presets_unverified")
        values = json.loads(packs[0])
        if (not isinstance(values, list) or not 1 <= len(values) <= 20
                or any(type(g) is not int or not 0 < g <= 100000 for g in values)
                or len(set(values)) != len(values)):
            raise OKError("ruby_presets_unverified")
        vals.append(values)
    if vals[0] != vals[1]:
        raise OKError("ruby_presets_sources_disagree")
    return vals[0]


def ruby_pack_options(root, info):
    from cart import round_ratio
    price, grams, minimum = info["basePrice"], info["baseGrams"], info["minGrams"]
    if any(type(x) is not int or x <= 0 for x in (price, grams, minimum)) or minimum != grams:
        raise OKError("invalid_product_data")
    presets = ruby_presets(root)
    if grams not in presets or min(presets) < minimum:
        raise OKError("ruby_presets_unverified")
    return [{"grams": g, "price": round_ratio(price * g, grams)} for g in presets]


def ruby_description(root, info, *, legacy=False):
    options = ruby_pack_options(root, info)
    lines = ["\u2022 "+str(o["grams"])+" \u0433 - "+format(o["price"],",").replace(","," ")+" \u20bd" for o in options]
    text = RUBY_DESCRIPTION_TEMPLATE.format(packs="\n".join(lines))
    if legacy:
        return text
    start=text.index("🍃 Как заваривать")
    packs=text.index("📦 Доступная фасовка")
    delivery=text.index("🚚 Доставка")
    return text[:start]+text[packs:delivery]+text[start:packs]+text[delivery:]



# Editorial copy for the six remaining confirmed storefront SKUs. Keep the
# Ruby's historic approval is preserved separately from the current sync copy.
BATCH_COPY = {
    "gaba_topaz": {
        "path": "gaba-topaz", "lead": "Золотистый настой с ароматом цветов и карамели.",
        "facts": ("Топаз (GABA Topaz) даёт мягкий настой.",),
        "heading": "ГАБА Топаз (GABA Topaz)",
        "intro": "Мягкий чай с золотистым настоем, ароматом цветов и карамели. Отличный выбор, чтобы познакомиться с другим вкусом коллекции ГАБА.",
        "guide": "gaba",
    },
    "gaba_diamond": {
        "path": "gaba-brilliant", "lead": "Премиальный ферментированный чай GABA Diamond.",
        "facts": ("Бриллиант — третий сорт в коллекции ГАБА.", "можно взять по небольшой порции каждого сорта."),
        "heading": "ГАБА Бриллиант (GABA Diamond)",
        "intro": "Премиальный ферментированный чай из коллекции ГАБА. Возьмите небольшую порцию, чтобы сравнить его с Рубиновой и Топазом и выбрать любимый сорт.",
        "guide": "gaba",
    },
    "puer_tea": {
        "path": "puer-korolevskiy", "lead": "Выдержанный шу пуэр с древесно-ореховым вкусом.",
        "facts": ("У Королевского пуэра густой настой.",),
        "heading": "Пуэр Королевский",
        "intro": "Выдержанный шу пуэр с густым настоем и древесно-ореховым вкусом. Для тех, кто предпочитает насыщенное, неспешное чаепитие.",
        "guide": "puer",
    },
    "puer_xiatuo": {
        "path": "puer-sya-tuo", "lead": "Порционный пуэр в форме маленьких гнёзд.",
        "facts": ("Чай спрессован в отдельные порции.", "количество гнёзд может различаться."),
        "heading": "Пуэр Ся-То",
        "intro": "Порционный пуэр в форме маленьких гнёзд. Удобно взять с собой на работу или в дорогу. Заказ рассчитывается по общему весу, поэтому количество гнёзд может различаться.",
        "guide": "puer",
    },
    "chanterelle_1": {
        "path": "lisichki-svezhie-1-sort", "lead": "Крупные отборные лесные грибы.",
        "facts": ("Цена указана за вес свежих лисичек.", "уточните у нас наличие, дату сбора"),
        "heading": "Свежие лисички 1-го сорта",
        "intro": "Крупные отборные лесные лисички. Первый сорт подойдёт тем, кому важен размер грибов. Цена указана за вес свежих лисичек.",
        "guide": "fresh",
    },
    "chanterelle_2": {
        "path": "lisichki-svezhie-2-sort", "lead": "Сибирские лисички по более низкой цене за килограмм.",
        "facts": ("какие лисички есть в сегодняшней партии", "Второй сорт стоит дешевле."),
        "heading": "Свежие лисички 2-го сорта",
        "intro": "Свежие сибирские лисички по более низкой цене за килограмм. Размер грибов может различаться от партии к партии: если он важен, уточните его перед заказом.",
        "guide": "fresh",
    },
    "lion_mane_1kg": {
        "path": "mitseliy-ezhovika", "lead": "Ежовик гребенчатый российского производства.",
        "facts": ("В продаже мицелий ежовика гребенчатого.", "Обе позиции — мицелий ежовика гребенчатого."),
        "heading": "Мицелий ежовика",
        "intro": "Мицелий ежовика гребенчатого российского производства. Розничные фасовки и оптовые партии одного продукта.",
        "guide": "mycelium",
    },
    "taiga_herbs": {
        "path": "taezhnyy-sbor-trav", "lead": "Травяной сбор из Сибири и с Алтая.",
        "facts": ("Состав конкретной партии и способ заваривания уточните перед заказом.", "Уточните у нас состав текущей партии"),
        "heading": "Таёжный сбор трав",
        "intro": "Травяной сбор из Сибири и с Алтая. Доступен в нескольких фасовках.",
        "guide": "herbs",
    },
}
GUIDE_FACTS = {
    "mycelium": ("Для небольших заказов выбирайте розничную фасовку, для крупных партий — оптовую.",),
    "herbs": ("Состав конкретной партии и способ заваривания уточните перед заказом.",),
    "gaba": ("Возьмите 5–7 г чая на чайник и воду температурой 85–90 °C.", "Заваривайте короткими проливами.", "одной закладки может хватить на 6–8 проливов."),
    "puer": ("Нагрейте воду до 95–98 °C.", "через 5 секунд слейте первый настой.", "Время следующих проливов подберите по вкусу."),
    "fresh": ("Для свежих лисичек отдельно уточняем возможность и сроки доставки по конкретному адресу.", "Для свежих лисичек уточните возможность отправки перед заказом."),
}
GUIDE_COPY = {
    "mycelium": "📋 Перед заказом\n\nУсловия упаковки и отправки оптовой партии уточните заранее.",
    "herbs": "📋 Перед заказом\n\nУточните состав текущей партии и способ заваривания.",
    "gaba": "🍃 Как заваривать\n\nВозьмите 5-7 г чая на чайник и воду температурой 85-90 °C. Заваривайте короткими проливами. Одной закладки может хватить на 6-8 проливов.",
    "puer": "🍃 Как заваривать\n\nНагрейте воду до 95-98 °C. Залейте чай и через 5 секунд слейте первый настой. Время следующих проливов подберите по вкусу.",
    "fresh": "🍄 Перед заказом\n\nУточните наличие нужного количества, дату сбора и когда можно забрать заказ.",
}


def source_page_hash(path):
    """Preserve historical Windows approval hashes independent of Git checkout EOL.

    Only the line-ending representation of text HTML is canonicalized. All other
    bytes, including whitespace within a line and real content changes, remain
    significant. Photo hashing is unchanged.
    """
    raw = Path(path).read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    return hashlib.sha256(raw).hexdigest()


def batch_product_url(sku):
    return "https://forest-fair.ru/products/" + BATCH_COPY[sku]["path"] + "/"


def batch_pack_options(root, sku, info):
    """Actual storefront presets and the existing cart's rounding, not static prices."""
    from cart import round_ratio
    if sku not in BATCH_COPY and sku not in COMBINED_SKUS:
        raise OKError("batch_scope")
    price, grams, minimum = info["basePrice"], info["baseGrams"], info["minGrams"]
    if any(type(x) is not int or x <= 0 for x in (price, grams, minimum)) or grams != minimum:
        raise OKError("invalid_product_data")
    presets = []
    for name in ("index.htm", "index.html"):
        source = (Path(root) / name).read_text(encoding="utf-8")
        matches = re.findall(r'\{\s*id\s*:\s*["\']' + re.escape(sku) + r'["\']\s*,(.{0,2000}?)\bcategory\s*:', source, re.S)
        if len(matches) != 1:
            raise OKError("batch_presets_unverified")
        packs = re.findall(r'\bpresets\s*:\s*(\[[^\]]{1,200}\])', matches[0])
        if len(packs) != 1:
            raise OKError("batch_presets_unverified")
        values = json.loads(packs[0])
        if (not isinstance(values, list) or not 1 <= len(values) <= 20 or
                any(type(g) is not int or not minimum <= g <= 100000 for g in values)
                or len(set(values)) != len(values) or grams not in values):
            raise OKError("batch_presets_unverified")
        presets.append(values)
    if presets[0] != presets[1]:
        raise OKError("batch_presets_sources_disagree")
    return [{"grams": g, "price": round_ratio(price * g, grams)} for g in presets[0]]


def display_weight(g):
    return f"{g // 1000} кг" if g >= 1000 and g % 1000 == 0 else f"{g} г"



def lion_wholesale_offer(root):
    """One exact wholesale offer, never an independent listing."""
    root = Path(root)
    order = json.loads((root / "order_catalog.json").read_text(encoding="utf-8"), object_pairs_hook=unique_json_pairs)
    sku = "lion_mane"
    info = order[sku]
    path = root / "products" / "mitseliy-ezhovika-optom" / "index.html"
    raw = path.read_text(encoding="utf-8")
    if not all(f in raw for f in ("Обе позиции — мицелий ежовика гребенчатого.", "Оптовые партии российского мицелия ежовика гребенчатого.", "Перед крупным заказом уточните доступный объём партии, упаковку и способ отправки")):
        raise OKError("combined_offer_facts_changed")
    parser = ProductPage()
    parser.feed(raw)
    val = json.loads("".join(parser.ld), object_pairs_hook=unique_json_pairs)
    rows = [x for x in (val if isinstance(val,list) else [val]) if isinstance(x,dict) and x.get("@type")=="Product" and x.get("sku")==sku]
    if len(rows)!=1:
        raise OKError("combined_offer_invalid")
    item=rows[0];o=item["offers"]; spec=o["priceSpecification"]
    url="https://forest-fair.ru/products/mitseliy-ezhovika-optom/"
    if (o["url"] != url or not price_equal(info["basePrice"],o["price"]) or not price_equal(info["basePrice"],spec["price"])
            or o["priceCurrency"]!="RUB" or spec["priceCurrency"]!="RUB"
            or spec["referenceQuantity"]!={"@type":"QuantitativeValue","value":info["baseGrams"],"unitCode":"GRM"}
            or type(info["available"]) is not bool
            or o["availability"]!=("https://schema.org/InStock" if info["available"] else "https://schema.org/OutOfStock")):
        raise OKError("combined_offer_invalid")
    photos=item["image"] if isinstance(item["image"],list) else [item["image"]]
    if len(photos)!=1:
        raise OKError("combined_offer_photo_invalid")
    rel=safe_site_url(photos[0],"/Pictures/").lstrip("/")
    photo=(root/rel).resolve()
    if not photo.is_relative_to((root/"Pictures").resolve()) or not photo.is_file() or not 0<photo.stat().st_size<=MAX_PHOTO:
        raise OKError("combined_offer_photo_invalid")
    return {"sku":sku,"url":url,"available":info["available"],"pack_options":batch_pack_options(root,sku,info),
            "source_order_entry_hash":digest(info),"source_page_sha256":source_page_hash(path),
            "photo":{"relative":rel,"sha256":hashlib.sha256(photo.read_bytes()).hexdigest()}}


def batch_description(root, sku, info, lead):
    copy = BATCH_COPY[sku]
    page = Path(root) / "products" / copy["path"] / "index.html"
    source = page.read_text(encoding="utf-8")
    facts = copy["facts"] + GUIDE_FACTS[copy["guide"]] + ("пос. Зональная Станция", "Согласуйте время по телефону")
    if copy["guide"] != "fresh":
        facts += ("Доставка по Томску и России",)
    if lead != copy["lead"] or not all(fact in source for fact in facts):
        raise OKError("batch_source_facts_changed")
    packs = "\n".join("• " + display_weight(p["grams"]) + " - " + format(p["price"], ",").replace(",", " ") + " ₽"
                      for p in batch_pack_options(root, sku, info))
    delivery = ("🚚 Доставка по согласованию. Для свежих лисичек уточните возможность и сроки доставки по конкретному адресу. "
                "Отправку в другой город согласуйте заранее." if copy["guide"] == "fresh" else "🚚 Доставка по Томску и всей России.")
    pack_text = "📦 Доступные фасовки\n\n" + packs
    if sku == "lion_mane_1kg":
        wholesale = lion_wholesale_offer(root)
        if wholesale["available"]:
            wholesale_lines = "\n".join("• " + display_weight(p["grams"]) + " - " + format(p["price"], ",").replace(",", " ") + " ₽"
                                        for p in wholesale["pack_options"])
            pack_text += "\n\nОптовые партии\n\n" + wholesale_lines + "\n" + wholesale["url"]
        else:
            pack_text += "\n\nОптовая позиция пока недоступна."
    result = "\n\n".join((copy["heading"], copy["intro"],
                         pack_text, GUIDE_COPY[copy["guide"]],
                         delivery + "\nСамовывоз в пос. Зональная Станция по предварительному звонку.",
                         "Выберите подходящий вес и оформите заказ на нашем сайте.",
                         "🌿 Forest Fair | Лесная ярмарка"))
    if FORBIDDEN.search(result):
        raise OKError("unsafe_product_text")
    return result


def load_desired(root, *, ruby_legacy=False):
    root = Path(root).resolve()
    order = json.loads((root / "order_catalog.json").read_text(encoding="utf-8"), object_pairs_hook=unique_json_pairs)
    if not isinstance(order, dict):
        raise OKError("invalid_catalog")
    pages = {}
    for page in sorted((root / "products").glob("*/index.html")):
        parser = ProductPage()
        parser.feed(page.read_text(encoding="utf-8"))
        if not parser.ld:
            continue
        data = json.loads("".join(parser.ld), object_pairs_hook=unique_json_pairs)
        if not isinstance(data, list):
            data = [data]
        for item in data:
            if isinstance(item, dict) and item.get("@type") == "Product" and item.get("sku") in ALLOWED:
                sku = item["sku"]
                if sku in pages:
                    raise OKError("duplicate_source_sku")
                pages[sku] = (item, " ".join(" ".join(parser.lead).split()))
    desired, excluded = {}, []
    for sku, info in sorted(order.items()):
        if sku not in ALLOWED:
            excluded.append({"sku": sku, "category": REVIEW_ONLY.get(sku, "excluded"), "action": "skip_combined" if sku in COMBINED_SKUS else "skip_policy"})
            continue
        if sku not in pages:
            raise OKError("missing_product_page")
        item, lead = pages[sku]
        # Actual price/availability ONLY from order catalogue, descriptions from product page lead.
        price, grams, minimum = info["basePrice"], info["baseGrams"], info["minGrams"]
        if any(type(x) is not int or x <= 0 for x in (price, grams, minimum)) or type(info["available"]) is not bool:
            raise OKError("invalid_product_data")
        if minimum != grams:
            raise OKError("price_unit_requires_review")
        title = item["name"]
        if not isinstance(title, str) or not title or not lead or FORBIDDEN.search(title + " " + lead):
            raise OKError("unsafe_product_text")
        url = item["offers"]["url"]
        safe_site_url(url, "/products/")
        images = item["image"]
        if isinstance(images, str):
            images = [images]
        if not isinstance(images, list) or not 1 <= len(images) <= 5:
            raise OKError("invalid_photo_list")
        photos = []
        for image in images:
            rel = safe_site_url(image, "/Pictures/").lstrip("/")
            path = (root / rel).resolve()
            if not path.is_relative_to(root / "Pictures") or not path.is_file() or not 0 < path.stat().st_size <= MAX_PHOTO:
                raise OKError("missing_product_photo")
            photos.append({"relative": rel, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
        description = f"{lead}\nЦена за {grams} г. Вес и условия заказа уточняйте на странице товара."
        # Canonical real Ruby product: keep editorial copy shared by the generic
        # sync and the isolated canary, but fail closed if the supporting page changes.
        if sku == "gaba_tea" and url == RUBY_URL:
            ruby_page = root / "products" / "gaba-rubinovaya" / "index.html"
            source = ruby_page.read_text(encoding="utf-8")
            if lead != RUBY_SOURCE_FACTS[0] or not all(fact in source for fact in RUBY_SOURCE_FACTS):
                raise OKError("ruby_source_facts_changed")
            description = ruby_description(root, info, legacy=ruby_legacy)
            if not ruby_legacy:
                title += " (" + display_weight(grams) + ")"
        elif sku in BATCH_COPY and (url == batch_product_url(sku) or
                                    ((root / "index.htm").is_file() and (root / "index.html").is_file())):
            if url != batch_product_url(sku):
                raise OKError("batch_source_url_changed")
            # The stock patch removes obsolete fresh-availability copy.
            # For these explicitly unavailable products only, require the
            # matching OutOfStock source rather than old availability claims.
            if sku in OWNER_STOCK_HOLD and info["available"] is False:
                if (lead != BATCH_COPY[sku]["lead"] or
                        item["offers"].get("availability") != "https://schema.org/OutOfStock"):
                    raise OKError("batch_unavailable_source_mismatch")
                description = f"{lead}\n\nНет в наличии."
            else:
                description = batch_description(root, sku, info, lead)
            title += " (" + display_weight(grams) + ")"
        available = info["available"] and not (sku in OWNER_STOCK_HOLD and url == batch_product_url(sku))
        desired[sku] = {"title": title, "description": description,
                        "price": price, "available": available, "category": ALLOWED[sku],
                        "url": url, "photos": photos, "lifetime": LIFETIME}
    return desired, excluded


async def paged(client, method, key, *, allow_compact_empty=False, **params):
    rows, seen = [], set()
    for _ in range(50):
        value = await client.call(method, count=50, **params)
        # Actual OK API (empty product inventory): exactly {"inconsistent": false}.
        # Only accept a first-page, unversioned SHORT_PRODUCT.1 list response,
        # with explicit caller corroboration. Never accept partial/continuation pages.
        if (allow_compact_empty and key == "short_products" and
                method in {"market.getProducts", "market.getByCatalog"} and
                params.get("features") == "SHORT_PRODUCT.1" and "etag" not in params
                and "anchor" not in params and not rows and not seen
                and isinstance(value, dict) and set(value) == {"inconsistent"}
                and value["inconsistent"] is False):
            return []
        if not isinstance(value, dict) or not isinstance(value.get(key), list) or type(value.get("has_more")) is not bool or value.get("inconsistent"):
            raise OKError("incomplete_inventory")
        rows.extend(value[key])
        if not value["has_more"]:
            total = value.get("totalCount")
            if isinstance(total, int) and total > len(rows):
                raise OKError("incomplete_inventory")
            return rows
        anchor = value.get("anchor")
        if not isinstance(anchor, str) or not anchor or anchor in seen:
            raise OKError("invalid_paging")
        seen.add(anchor)
        params["anchor"] = anchor
    raise OKError("inventory_limit")


def match_catalogs(rows, gid):
    mapped = {}
    for category, name in CATALOG_NAMES.items():
        matches = [r for r in rows if isinstance(r, dict) and r.get("name") == name and str(r.get("group_id")) == gid]
        if len(matches) != 1 or not str(matches[0].get("id", "")).isdecimal():
            raise OKError("catalog_mapping_requires_review")
        mapped[category] = str(matches[0]["id"])
    if len(set(mapped.values())) != len(mapped):
        raise OKError("duplicate_catalog_mapping")
    return mapped


def product_projection(product, block, media):
    """Same stable fields for approved snapshot and final pre-write read."""
    text_blocks = [b.get("text") for b in media if isinstance(b, dict) and b.get("type") == "text"]
    if len(text_blocks) == 1 and isinstance(block.get("product_title"), str):
        text_blocks.insert(0, block["product_title"])
    photo_blocks = [b for b in media if isinstance(b, dict) and b.get("type") == "photo"]
    # Real PRODUCT.1 with fields=* returns photo_refs=["group_photo:123"].
    # Older projections may expose photo_infos. Never count an unknown reference
    # or accept contradictory representations as a verified photograph.
    refs = []
    for b in photo_blocks:
        legacy = b.get("photo_infos")
        actual = b.get("photo_refs")
        if "photo_refs" in b:
            if not isinstance(actual, list) or not actual or any(
                    not isinstance(ref, str) or re.fullmatch(r"group_photo:[0-9]+", ref) is None for ref in actual):
                raise OKError("missing_photo_details")
            ids = [ref.split(":", 1)[1] for ref in actual]
            if "photo_infos" in b:
                if not isinstance(legacy, list) or len(legacy) != len(ids):
                    raise OKError("inconsistent_photo_details")
                for info, rid in zip(legacy, ids):
                    if not isinstance(info, dict):
                        raise OKError("inconsistent_photo_details")
                    ident = info.get("photo_id", info.get("id"))
                    if ident is not None and str(ident) != rid:
                        raise OKError("inconsistent_photo_details")
            refs.extend(ids)
        elif isinstance(legacy, list):
            for info in legacy:
                ident = info.get("photo_id", info.get("id")) if isinstance(info, dict) else None
                refs.append(str(ident) if isinstance(ident, (str, int)) and not isinstance(ident, bool)
                            and re.fullmatch(r"[0-9]+", str(ident)) else None)
        else:
            raise OKError("missing_photo_details")
    named = [ref for ref in refs if ref is not None]
    if len(set(named)) != len(named):
        raise OKError("duplicate_photo_reference")
    # Real response additionally includes catalog_refs. Cross-check against
    # listing membership; missing optional legacy metadata is not invented.
    catalog_blocks = [b for b in media if isinstance(b, dict) and b.get("type") == "catalog"]
    catalog_ids = None
    if catalog_blocks:
        if len(catalog_blocks) != 1:
            raise OKError("unknown_catalog_details")
        values = catalog_blocks[0].get("catalog_refs")
        if not isinstance(values, list) or any(
                not isinstance(ref, str) or re.fullmatch(r"catalog:[0-9]+", ref) is None for ref in values):
            raise OKError("unknown_catalog_details")
        catalog_ids = [ref.split(":", 1)[1] for ref in values]
        if len(catalog_ids) != len(set(catalog_ids)):
            raise OKError("duplicate_catalog_reference")
    result = {"owner_ref": product.get("owner_ref"), "url": block.get("partner_link", ""),
              "price": str(block.get("product_price_number", "")), "text": text_blocks,
              "product_title": block.get("product_title"), "currency": block.get("product_ccy"),
              "photo_count": len(refs), "photo_ids": refs, "lifetime": block.get("product_lifetime")}
    if catalog_ids is not None:
        result["catalog_refs"] = sorted(catalog_ids)
    return result


async def snapshot(client, known):
    gid = client.settings.group
    catalog_rows = await paged(client, "market.getCatalogsByGroup", "catalogs",
                              gid=gid, fields="id,name,group_id,size")
    catalogs = match_catalogs(catalog_rows, gid)
    sizes = {str(r["id"]): r.get("size") for r in catalog_rows if isinstance(r, dict) and "id" in r}
    all_catalogs_empty = bool(catalog_rows) and all(
        isinstance(r, dict) and type(r.get("size")) is int and r["size"] == 0 for r in catalog_rows)
    group_rows = {}
    for tab in ("PRODUCTS", "ON_MODERATION", "OWN"):
        rows = await paged(client, "market.getProducts", "short_products",
                           gid=gid, tab=tab, fields="*",
                           features="SHORT_PRODUCT.1",
                           allow_compact_empty=(tab != "PRODUCTS" or all_catalogs_empty))
        for r in rows:
            if not isinstance(r, dict) or not str(r.get("id", "")).isdecimal() or r.get("status") not in STATUS:
                raise OKError("unknown_product_schema")
            rid = str(r["id"])
            previous = group_rows.get(rid)
            if previous and previous["status"] != r["status"]:
                raise OKError("inconsistent_product_status")
            group_rows[rid] = {"status": r["status"], "moderation": bool(r.get("on_moderation")) or bool((previous or {}).get("moderation")), "catalogs": []}
    for category, cid in catalogs.items():
        size = sizes.get(cid)
        rows = await paged(client, "market.getByCatalog", "short_products",
                           gid=gid, catalog_id=cid, fields="id,status", features="SHORT_PRODUCT.1",
                           allow_compact_empty=(type(size) is int and size == 0))
        if type(size) is int and size > len(rows):
            raise OKError("incomplete_catalog_inventory")
        for r in rows:
            rid = str(r.get("id", "")) if isinstance(r, dict) else ""
            if rid not in group_rows:
                raise OKError("inconsistent_catalog_inventory")
            group_rows[rid]["catalogs"].append(cid)
    ids = sorted(set(group_rows) | {v["remote_id"] for v in known.values()})
    for i in range(0, len(ids), 20):
        batch = ids[i:i+20]
        data = await client.call("market.getByIds", product_ids=",".join(batch),
                                 fields="*",
                                 features="PRODUCT.1")
        if not isinstance(data, dict) or not isinstance(data.get("products"), list):
            raise OKError("unknown_product_details")
        seen_details = set()
        for product in data["products"]:
            rid = str(product.get("id", "")) if isinstance(product, dict) else ""
            if rid in seen_details:
                raise OKError("duplicate_remote_id")
            seen_details.add(rid)
            if rid not in batch or product.get("owner_ref") != "group:" + gid:
                raise OKError("unexpected_product_owner")
            media = product.get("media")
            if not isinstance(media, list):
                raise OKError("unknown_product_media")
            blocks = [b for b in media if isinstance(b, dict) and b.get("type") == "product"]
            if len(blocks) != 1:
                raise OKError("unknown_product_media")
            block = blocks[0]
            # Known closed products may be absent from listings; verify group and exact ID above.
            if rid not in group_rows:
                if block.get("product_status") not in STATUS:
                    raise OKError("missing_closed_status")
                group_rows[rid] = {"status": block["product_status"], "moderation": bool(product.get("on_moderation")), "catalogs": []}
            if block.get("product_status") not in (None, group_rows[rid]["status"]):
                raise OKError("inconsistent_product_status")
            projection = product_projection(product, block, media)
            if ("catalog_refs" in projection and group_rows[rid]["status"] == "ACTIVE"
                    and set(projection["catalog_refs"]) != set(group_rows[rid]["catalogs"])):
                raise OKError("inconsistent_catalog_inventory")
            group_rows[rid]["moderation"] = group_rows[rid]["moderation"] or bool(product.get("on_moderation"))
            group_rows[rid].update(projection, timing=timing_fields(product, block))
    if any("url" not in row for row in group_rows.values()):
        raise OKError("incomplete_product_details")
    return catalogs, group_rows


def price_equal(local, remote):
    try:
        return Decimal(str(local)) == Decimal(str(remote))
    except InvalidOperation:
        return False


def same_text(local, remote):
    return isinstance(remote, list) and all(isinstance(t, str) for t in remote) and [" ".join(t.split()) for t in local] == [" ".join(t.split()) for t in remote]


def build_plan(gid, desired, excluded, catalogs, remote, known, now=None, *, online=False, pending=(), scope=None):
    now = int(time.time()) if now is None else now
    rows = []
    owners, local_links, remote_links = {}, {}, {}
    for sku, record in known.items():
        rid = record.get("remote_id")
        if not isinstance(rid, str) or re.fullmatch(r"[0-9]+", rid) is None:
            raise OKError("invalid_mapped_remote_id")
        owners.setdefault(rid, set()).add(sku)
    for sku, product in desired.items():
        link = product_identity(product["url"])
        if link is None:
            raise OKError("invalid_product_identity")
        local_links.setdefault(link, set()).add(sku)
    for rid, product in remote.items():
        if not isinstance(rid, str) or re.fullmatch(r"[0-9]+", rid) is None:
            raise OKError("invalid_remote_id")
        link = product_identity(product.get("url"))
        if link is not None:
            remote_links.setdefault(link, set()).add(rid)
    unknown = {rid for rid, r in remote.items() if rid not in owners and product_identity(r.get("url")) not in local_links}
    # Pending orphan writes cannot be adopted by a different, newly named SKU.
    orphan_pending = set(pending) - set(desired)
    for sku, product in sorted(desired.items()):
        prev = known.get(sku)
        fp = digest(product)
        cid = catalogs[product["category"]]
        identity = product_identity(product["url"])
        candidates = sorted(remote_links.get(identity, ()))
        rid = prev["remote_id"] if prev else candidates[0] if len(candidates) == 1 else None
        current = remote.get(rid)
        reason = None
        if sku in pending or (orphan_pending and not prev):
            action, reason = "blocked", "unresolved_prior_write"
        elif len(local_links[identity]) != 1:
            action, reason = "blocked", "duplicate_local_url"
        elif rid and owners.get(rid, {sku}) != {sku}:
            action, reason = "blocked", "remote_id_assigned_to_other_sku"
        elif len(candidates) > 1 or (rid and candidates and rid not in candidates):
            action, reason = "blocked", "duplicate_remote_url"
        elif prev and not current:
            action, reason = "blocked", "mapped_remote_id_missing"
        elif rid and (not current or current.get("url") != product["url"]):
            action, reason = "blocked", "remote_identity_mismatch"
        elif current and current.get("moderation"):
            action, reason = "blocked", "on_moderation"
        elif not rid:
            if not product["available"]:
                action = "skip_unavailable"
            elif unknown:
                action, reason = "blocked", "unmatched_remote_items"
            else:
                action = "create"
        elif current["status"] in {"SOLD", "AUTO_CLOSED", "OUT_OF_STOCK"}:
            action, reason = "blocked", "manual_or_platform_status_requires_review"
        elif current["status"] == "CLOSED":
            if not (prev and prev["status"] == "CLOSED" and prev.get("closed_by_sync") is True):
                action, reason = "blocked", "manual_closure_requires_review"
            elif not product["available"]:
                action = "noop"
            else:
                action = "reopen" if prev["fingerprint"] == fp else "edit_then_reopen"
        elif current["status"] != "ACTIVE":
            action, reason = "blocked", "unsupported_status"
        elif prev and prev["status"] != "ACTIVE":
            action, reason = "blocked", "remote_status_changed_requires_review"
        elif not product["available"]:
            action, reason = ("close", None) if prev else ("blocked", "unmanaged_card_requires_review")
        elif not prev:
            action = "adopt_edit"
        elif (prev["fingerprint"] != fp or cid not in current["catalogs"] or
              not price_equal(product["price"], current.get("price")) or
              not same_text([product["title"], product["description"]], current.get("text")) or
              current.get("photo_count") != len(product["photos"])):
            action = "edit"
        elif 0 < prev.get("estimated_expires_at", 0) <= now + RENEW_WINDOW:
            action, reason = "renew", "local_estimate_due"
        else:
            action = "noop"
        # A TTL might be a countdown. Emit the raw value outside the approval hash.
        plan_remote = None
        if current:
            plan_remote = dict(current)
            if "timing" in current:
                plan_remote["timing"] = {k: v for k, v in current["timing"].items() if k != "status_ttl_raw"}
        rows.append({"sku": sku, "action": action, "reason": reason, "remote_id": rid,
                     "catalog_id": cid, "fingerprint": fp, "product": product,
                     "previous": prev, "remote_status": current["status"] if current else None,
                     "remote": plan_remote, "revision": (prev or {}).get("revision", 0),
                     "estimated_expires_at": (prev or {}).get("estimated_expires_at") or None,
                     "server_confirmed_expires_at": None})
    for sku in set(known) - set(desired):
        rows.append({"sku": sku, "action": "blocked", "reason": "source_removed_or_policy_changed_no_delete"})
    if scope is not None:
        if not scope or not set(scope).issubset(desired):
            raise OKError("invalid_scope")
        rows = [row for row in rows if row["sku"] in scope]
    return {"plan_version": 3, "group": gid, "online": online, "catalogs": catalogs, "scope": sorted(set(scope)) if scope is not None else None,
            "rows": rows, "excluded": excluded}


async def verify_before_create(client, ledger, gid, row, desired, excluded, catalogs):
    """Re-list after photo preparation. Compare the exact proposed creation again."""
    known = ledger.products(gid)
    latest_catalogs, latest_remote = await snapshot(client, known)
    pending = pending_skus(ledger, gid, desired) - {row["sku"]}
    latest = build_plan(gid, desired, excluded, latest_catalogs, latest_remote, known,
                        online=True, pending=pending, scope=[row["sku"]])
    if (latest_catalogs != catalogs or len(latest["rows"]) != 1
            or digest(latest["rows"][0]) != digest(row)):
        raise OKError("plan_changed")


async def verify_before_existing_write(client, gid, rid, expected, *, edited_product=None):
    """Compare significant available fields directly before the card mutation.
    There is no documented atomic CAS; this reduces but cannot eliminate a race.
    """
    data = await client.call("market.getByIds", product_ids=rid,
                             fields="*", features="PRODUCT.1")
    if not isinstance(data, dict) or not isinstance(data.get("products"), list) or len(data["products"]) != 1:
        raise OKError("remote_state_changed")
    product = data["products"][0]
    if (not isinstance(product, dict) or str(product.get("id")) != rid
            or product.get("owner_ref") != "group:" + gid or product.get("on_moderation")):
        raise OKError("remote_state_changed")
    media = product.get("media")
    blocks = [b for b in media if isinstance(b, dict) and b.get("type") == "product"] if isinstance(media, list) else []
    if len(blocks) != 1 or blocks[0].get("product_status") != expected.get("status"):
        raise OKError("remote_state_changed")
    try:
        actual = product_projection(product, blocks[0], media)
        if not isinstance(actual["text"], list) or not actual["text"] or not all(isinstance(t, str) for t in actual["text"]):
            raise OKError("remote_state_changed")
        actual_price = Decimal(actual["price"])
        if not actual_price.is_finite() or not actual["url"]:
            raise OKError("remote_state_changed")
    except (OKError, InvalidOperation, TypeError, ValueError):
        raise OKError("remote_state_changed") from None
    if edited_product is None:
        # Exact text comparison (not whitespace normalization): any admin edit
        # after approval must cause re-planning. Currency/optional IDs also bound.
        if (not price_equal(expected.get("price"), actual["price"])
                or any(actual[k] != expected.get(k) for k in actual if k != "price")
                or ("catalog_refs" in expected and actual.get("catalog_refs") != expected["catalog_refs"])):
            raise OKError("remote_state_changed")
    else:
        # edit_then_reopen already wrote the approved new content. Verify that
        # new content, not the pre-edit price, before the second mutation.
        if (not price_equal(edited_product["price"], actual["price"])
                or actual["text"] != [edited_product["title"], edited_product["description"]]
                or actual["url"] != edited_product["url"]
                or actual["owner_ref"] != expected["owner_ref"]
                or actual["photo_count"] != len(edited_product["photos"])
                or actual["lifetime"] != edited_product["lifetime"]
                or actual["product_title"] not in (None, edited_product["title"])
                or actual["currency"] not in (None, "RUB", expected.get("currency"))):
            raise OKError("remote_state_changed")


async def apply_plan(client, ledger, root, plan, approval):
    if not client.allow_write or plan.get("plan_version") != 3 or not plan["online"] or digest(plan) != approval:
        raise OKError("approval_required")
    if client.settings.group != plan["group"]:
        raise OKError("group_mismatch")
    # Serialize writers; stale lock after process crash must be manually reconciled.
    gate = "sync-lock:" + plan["group"]
    with closing(ledger.connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM operations WHERE key=?", (gate,)).fetchone():
            raise OKError("sync_locked")
        db.execute("INSERT INTO operations VALUES (?, 'pending', NULL, ?)", (gate, int(time.time())))
    try:
        # Re-read local state and remote inventory under the writer lock.
        known = ledger.products(plan["group"])
        wanted, excluded = load_desired(root)
        catalogs, remote = await snapshot(client, known)
        fresh = build_plan(plan["group"], wanted, excluded, catalogs, remote, known, online=True, pending=pending_skus(ledger, plan["group"], wanted), scope=plan["scope"])
        if digest(fresh) != approval:
            raise OKError("plan_changed")
        results = []
        for row in fresh["rows"]:
            action = row["action"]
            if action in {"noop", "blocked", "skip_unavailable"}:
                results.append((row["sku"], action))
                continue
            sku, gid, p = row["sku"], plan["group"], row["product"]
            if sku not in ALLOWED:
                raise OKError("policy_block")
            revision = row["revision"]
            key = ledger.reserve_product(gid, sku, revision, digest(row))
            if key is None:
                results.append((sku, "duplicate_or_pending"))
                continue
            write_dispatched = False
            try:
                rid = row["remote_id"]
                estimate = (row["previous"] or {}).get("estimated_expires_at", 0)
                if action in {"create", "edit", "adopt_edit", "renew", "edit_then_reopen"}:
                    photos = []
                    for photo in p["photos"]:
                        token = await client.photo(Path(root) / photo["relative"], expected_hash=photo["sha256"])
                        photos.append({"id": token})
                    media = [{"type": "text", "text": p["title"]}, {"type": "text", "text": p["description"]},
                             {"type": "photo", "list": photos},
                             {"type": "product", "price": p["price"], "lifetime": LIFETIME, "partner_link": p["url"]}]
                    kwargs = {"attachment": compact({"media": media}), "catalog_ids": row["catalog_id"]}
                    if action == "create":
                        await verify_before_create(client, ledger, gid, row, wanted, excluded, catalogs)
                        write_dispatched = True
                        response = await client.call("market.add", gid=gid, type="GROUP_PRODUCT", **kwargs)
                    else:
                        await verify_before_existing_write(client, gid, rid, row["remote"])
                        write_dispatched = True
                        response = await client.call("market.edit", product_id=rid, **kwargs)
                    new_id = str(response.get("product_id", "")) if isinstance(response, dict) else ""
                    if not isinstance(response, dict) or response.get("success") is not True or not new_id.isdecimal() or (rid and new_id != rid):
                        raise OKError("unconfirmed_market_write")
                    rid = new_id
                    estimate = int(time.time()) + LIFETIME * 86400
                status = row["remote_status"] or "ACTIVE"
                if action in {"close", "reopen", "edit_then_reopen"}:
                    status = "CLOSED" if action == "close" else "ACTIVE"
                    await verify_before_existing_write(client, gid, rid, row["remote"],
                                                       edited_product=p if action == "edit_then_reopen" else None)
                    write_dispatched = True
                    response = await client.call("market.setStatus", product_id=rid, product_status=status)
                    if not isinstance(response, dict) or response.get("success") is not True:
                        raise OKError("unconfirmed_status_write")
                    # setStatus does not document resetting lifetime. Preserve estimate.
                # Closing does not copy a new content fingerprint to the remote record.
                fp = (row["previous"] or {}).get("fingerprint", "") if action == "close" else row["fingerprint"]
                ledger.complete_product(key, gid, sku, rid, fp, status, estimate, revision, closed_by_sync=(action == "close"))
                results.append((sku, action))
            except BaseException:
                # A photo token may have been allocated; it is not a product.
                # Only release reservation when no card mutation was dispatched.
                if not write_dispatched:
                    ledger.cancel_product_before_write(key)
                raise
        return results
    finally:
        with closing(ledger.connect()) as db, db:
            db.execute("DELETE FROM operations WHERE key=?", (gate,))


def pending_skus(ledger, gid, wanted):
    if not ledger.path.exists():
        return set()
    prefix = f"market:{gid}:"
    with closing(ledger.read_only()) as db:
        keys = db.execute("SELECT key FROM operations WHERE substr(key,1,?)=? AND state='pending'",
                          (len(prefix), prefix))
        return {key[len(prefix):].split(":", 1)[0] for (key,) in keys}


async def main_async(args):
    settings = Settings()
    root = Path(args.root)
    desired, excluded = load_desired(root)
    scope = sorted(set(args.sku)) if args.sku else None
    if scope is not None and not set(scope).issubset(desired):
        raise OKError("invalid_scope")
    if not args.online and not args.apply:
        plan = build_plan(settings.group or "offline", desired, excluded,
                          {key: name for key, name in CATALOG_NAMES.items()}, {}, {}, online=False, scope=scope)
        print(json.dumps({"plan": plan, "hash": digest(plan)}, ensure_ascii=False, indent=2))
        return
    if args.apply and settings.mode != "live":
        raise OKError("write_disabled")
    settings.require_credentials()
    ledger = Ledger(settings.db)
    known = ledger.products(settings.group)
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25, connect=8)) as session:
        client = Client(session, settings, allow_write=bool(args.apply))
        catalogs, remote = await snapshot(client, known)
        plan = build_plan(settings.group, desired, excluded, catalogs, remote, known, online=True, pending=pending_skus(ledger, settings.group, desired), scope=scope)
        if args.apply:
            print(compact(await apply_plan(client, ledger, root, plan, args.apply)))
        else:
            print(json.dumps({"plan": plan, "hash": digest(plan),
                              "timing_observations": {rid: r.get("timing") for rid, r in remote.items()}},
                             ensure_ascii=False, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=str(ROOT), help="Path to actual storefront checkout")
    parser.add_argument("--sku", action="append", help="Limit plan/apply to explicitly selected permitted SKU; repeatable")
    parser.add_argument("--online", action="store_true", help="Read-only API preview")
    parser.add_argument("--apply", metavar="APPROVED_PLAN_HASH", help="Write only in explicit live mode")
    args = parser.parse_args()
    try:
        asyncio.run(main_async(args))
    except OKError as exc:
        print(f"OK market: {exc}")
        raise SystemExit(2) from None
    except Exception as exc:
        print(f"OK market failed ({type(exc).__name__})")
        raise SystemExit(2) from None


if __name__ == "__main__":
    main()
