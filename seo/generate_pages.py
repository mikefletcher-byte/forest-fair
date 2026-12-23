#!/usr/bin/env python3
"""Generate product pages, sitemap and YML preview from the current order catalog."""

from __future__ import annotations

import base64
import re
import json
import sys
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

from categories import ITEMS, SECTIONS
from pages import product_page, section_page, home_page

ROOT = Path(__file__).resolve().parents[1]
BASE_URL = "https://forest-fair.ru"

# Only ordinary food and herbal products are listed here. Toxic amanita products
# are deliberately excluded from SEO pages, structured data and the sitemap.
SEO_CONTENT = {
    "chanterelle_1": {
        "slug": "lisichki-svezhie-1-sort",
        "image": "Pictures/chanterelle_1.jpg",
        "alt": "Свежие лисички, 1-й сорт",
        "description": "Свежие лисички 1-го сорта из каталога Forest Fair в Томске. На странице указаны базовая фасовка и цена; актуальное наличие можно уточнить при оформлении заказа.",
        "category": "Грибы",
    },
    "chanterelle_2": {
        "slug": "lisichki-svezhie-2-sort",
        "image": "Pictures/chanterelle_2.jpg",
        "alt": "Свежие лисички, 2-й сорт",
        "description": "Свежие лисички 2-го сорта из каталога Forest Fair в Томске. На странице указаны базовая фасовка и цена; актуальное наличие можно уточнить при оформлении заказа.",
        "category": "Грибы",
    },
    "gaba_tea": {
        "slug": "gaba-rubinovaya",
        "image": "Pictures/gaba_tea.jpg",
        "alt": "Чай Габба Рубиновая",
        "description": "Габба Рубиновая — чай из каталога Forest Fair. Базовая фасовка — 50 г; заказ и уточнение наличия доступны в каталоге магазина.",
        "category": "Чай",
    },
    "gaba_topaz": {
        "slug": "gaba-topaz",
        "image": "Pictures/gaba_topaz.jpg",
        "alt": "Чай Габба Топаз",
        "description": "Габба Топаз — чай из каталога Forest Fair. Базовая фасовка — 50 г; заказ и уточнение наличия доступны в каталоге магазина.",
        "category": "Чай",
    },
    "gaba_diamond": {
        "slug": "gaba-brilliant",
        "image": "Pictures/gaba_diamond.jpg",
        "alt": "Чай Габба Бриллиант",
        "description": "Габба Бриллиант — чай из каталога Forest Fair. Базовая фасовка — 50 г; заказ и уточнение наличия доступны в каталоге магазина.",
        "category": "Чай",
    },
    "puer_tea": {
        "slug": "puer-korolevskiy",
        "image": "Pictures/puer_tea.jpg",
        "alt": "Чай Пуэр Королевский",
        "description": "Пуэр Королевский — чай из каталога Forest Fair. Базовая фасовка — 50 г; заказ и уточнение наличия доступны в каталоге магазина.",
        "category": "Чай",
    },
    "puer_xiatuo": {
        "slug": "puer-sya-tuo",
        "image": "Pictures/puer_xiatuo.jpg",
        "alt": "Чай Пуэр Ся-То",
        "description": "Пуэр Ся-То — чай из каталога Forest Fair. Базовая фасовка — 50 г; заказ и уточнение наличия доступны в каталоге магазина.",
        "category": "Чай",
    },
    "lion_mane_1kg": {
        "slug": "mitseliy-ezhovika",
        "image": "Pictures/lion_mane_1kg.jpg",
        "alt": "Мицелий ежовика, розничная фасовка",
        "description": "Мицелий ежовика российского производства из каталога Forest Fair. Страница содержит сведения о базовой фасовке и цене; характеристики и маркировку сверяйте с информацией на упаковке.",
        "category": "Мицелий",
    },
    "lion_mane": {
        "slug": "mitseliy-ezhovika-optom",
        "image": "Pictures/lion_mane.jpg",
        "alt": "Мицелий ежовика, оптовая фасовка",
        "description": "Оптовая позиция мицелия ежовика российского производства из каталога Forest Fair. Базовая фасовка — 10 кг; характеристики и маркировку сверяйте с информацией на упаковке.",
        "category": "Мицелий",
    },
    "taiga_herbs": {
        "slug": "taezhnyy-sbor-trav",
        "image": "Pictures/taiga_herbs.jpg",
        "alt": "Таёжный сбор трав",
        "description": "Таёжный сбор трав из каталога Forest Fair. Базовая фасовка — 50 г; состав и рекомендации по использованию указаны на маркировке товара.",
        "category": "Травяные сборы",
    },
}

def format_weight(grams: int) -> str:
    if grams >= 1000 and grams % 1000 == 0:
        return f"{grams // 1000} кг"
    return f"{grams} г"

def market_yml(catalog: dict) -> str:
    """Build a review copy of a Yandex Market YML product feed."""
    categories = {}
    for info in SEO_CONTENT.values():
        categories.setdefault(info["category"], len(categories) + 1)

    generated_at = datetime.now().astimezone().isoformat(timespec="seconds")
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f"<yml_catalog date={quoteattr(generated_at)}>",
        "  <shop>",
        "    <name>Forest Fair</name>",
        "    <company>Forest Fair</company>",
        f"    <url>{BASE_URL}/</url>",
        "    <currencies><currency id=\"RUR\" rate=\"1\"/></currencies>",
        "    <categories>",
    ]
    for category, category_id in categories.items():
        lines.append(f"      <category id={quoteattr(str(category_id))}>{escape(category)}</category>")
    lines.extend(["    </categories>", "    <offers>"])

    for product_id, info in SEO_CONTENT.items():
        product = catalog[product_id]
        size = format_weight(int(product["baseGrams"]))
        available = "true" if product.get("available", False) else "false"
        product_name = product["title"]
        image_url = f"{BASE_URL}/{info['image']}"
        product_url = f"{BASE_URL}/products/{info['slug']}/"
        lines.extend([
            f"      <offer id={quoteattr(product_id)} available={quoteattr(available)}>",
            f"        <url>{escape(product_url)}</url>",
            f"        <price>{int(product['basePrice'])}</price>",
            "        <currencyId>RUR</currencyId>",
            f"        <categoryId>{categories[info['category']]}</categoryId>",
            f"        <picture>{escape(image_url)}</picture>",
            f"        <name>{escape(product_name)}</name>",
            "        <vendor>Forest Fair</vendor>",
            f"        <description>{escape(info['description'])}</description>",
            f"        <param name=\"Фасовка\">{escape(size)}</param>",
            "      </offer>",
        ])

    lines.extend(["    </offers>", "  </shop>", "</yml_catalog>", ""])
    return "\n".join(lines)

def storefront_data(source, catalog):
    """Reuse the exact thumbnails and weights shipped by the storefront."""
    if ITEMS.keys() != SEO_CONTENT.keys():
        raise ValueError("Check product allowlist against SEO_CONTENT")
    images = {}
    for key in ITEMS:
        match = re.search(r'id: "' + re.escape(key) + r'",\s+title: [^}]+', source)
        if not match:
            raise ValueError(f"No storefront record for {key}")
        row = match[0]
        product = catalog[key]
        # A missing flag is a visible item in renderCatalog().
        visible = not re.search(r"\bavailable:\s*false\b", row)
        if product.get("available") is not visible:
            raise ValueError(f"Inconsistent availability for {key}")
        for field in ("baseGrams", "basePrice", "minGrams"):
            value = int(re.search(rf"{field}: (\d+)", row)[1])
            if product[field] != value:
                raise ValueError(f"Inconsistent {field} for {key}")
        sizes = json.loads(re.search(r"presets: (\[[^\]]+\])", row)[1])
        if product["baseGrams"] not in sizes or min(sizes) < product["minGrams"]:
            raise ValueError(f"Invalid sizes for {key}")
        product["sizes"] = sizes
        encoded = re.search(r'img: "data:image/jpeg;base64,([^"]+)"', row)
        if encoded:
            images[key] = base64.b64decode(encoded[1], validate=True)
        else:
            local = re.search(r'img: "(Pictures/[A-Za-z0-9_]+[.]jpg)"', row)
            if not local or local[1] != SEO_CONTENT[key]["image"]:
                raise ValueError(f"Unverified storefront image for {key}")
            # Existing optimized thumbnails are retained, not replaced by full originals.
            images[key] = (ROOT / "assets" / "catalog" / f"{key}.jpg").read_bytes()
    return images


def main() -> None:
    sitemap = ROOT / "sitemap.xml"
    dates = {}
    if sitemap.exists():
        for node in ET.parse(sitemap).getroot():
            dates[node.findtext("{*}loc")] = node.findtext("{*}lastmod")
    today = datetime.now().date().isoformat()

    def save_page(output, url, html):
        if not output.exists() or output.read_text(encoding="utf-8") != html:
            output.write_text(html, encoding="utf-8", newline="\n")
            dates[url] = today

    catalog_path = ROOT / "order_catalog.json"
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    home = ROOT / "index.html"
    source = home.read_text(encoding="utf-8")
    images = storefront_data(source, catalog)
    for document in (home, ROOT / "index.htm"):
        original = document.read_bytes().decode("utf-8")
        updated = home_page(original, BASE_URL)
        if updated != original:
            document.write_bytes(updated.encode("utf-8"))
            if document == home:
                dates[BASE_URL + "/"] = today
    thumb_dir = ROOT / "assets" / "catalog"
    thumb_dir.mkdir(exist_ok=True)
    for key, data in images.items():
        (thumb_dir / f"{key}.jpg").write_bytes(data)
    pages = []
    for product_id, info in SEO_CONTENT.items():
        product = catalog.get(product_id)
        if not product:
            raise SystemExit(f"Missing product in order_catalog.json: {product_id}")
        slug = info["slug"]
        output = ROOT / "products" / slug / "index.html"
        output.parent.mkdir(parents=True, exist_ok=True)
        pages.append(f"{BASE_URL}/products/{slug}/")
        save_page(output, pages[-1], product_page(product_id, catalog, SEO_CONTENT, BASE_URL))

    for slug in SECTIONS:
        output = ROOT / "catalog" / slug / "index.html"
        output.parent.mkdir(parents=True, exist_ok=True)
        pages.append(f"{BASE_URL}/catalog/{slug}/")
        save_page(output, pages[-1], section_page(slug, catalog, SEO_CONTENT, BASE_URL))

    urls = [f"{BASE_URL}/", *pages]
    xml = '<?xml version="1.0" encoding="UTF-8"?>\n'
    xml += '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
    for url in urls:
        modified = f"<lastmod>{dates[url]}</lastmod>" if dates.get(url) else ""
        xml += f"  <url><loc>{escape(url)}</loc>{modified}</url>\n"
    xml += "</urlset>\n"
    (ROOT / "sitemap.xml").write_text(xml, encoding="utf-8", newline="\n")
    print(f"Generated {len(pages)} product and category pages; sitemap has {len(urls)} URLs.")
    if "--market-preview" in sys.argv[1:]:
        feed_path = ROOT / "seo" / "yandex-market-preview.xml"
        feed_path.write_text(market_yml(catalog), encoding="utf-8", newline="\n")

if __name__ == "__main__":
    main()
